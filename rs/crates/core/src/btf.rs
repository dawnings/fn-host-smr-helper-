//! BTF（BPF Type Format）解析。
//!
//! 目的：从 /sys/kernel/btf/vmlinux 里读出 `ahci_port_priv.rx_fis` 的结构体成员偏移，
//! 该偏移会作为模块参数 rx_fis_offset 传给 compat/smr_sata.c。
//!
//! 只实现只读解析所需的 BTF 子集：struct/union 成员偏移与位域。

use std::fmt;
use std::fs;
use std::path::Path;

const BTF_MAGIC: u16 = 0xeb9f;
const HEADER_LEN: usize = 24;

const KIND_INT: u8 = 1;
const KIND_PTR: u8 = 2;
const KIND_ARRAY: u8 = 3;
const KIND_STRUCT: u8 = 4;
const KIND_UNION: u8 = 5;
const KIND_ENUM: u8 = 6;
const KIND_FWD: u8 = 7;
const KIND_TYPEDEF: u8 = 8;
const KIND_VOLATILE: u8 = 9;
const KIND_CONST: u8 = 10;
const KIND_RESTRICT: u8 = 11;
const KIND_FUNC: u8 = 12;
const KIND_FUNC_PROTO: u8 = 13;
const KIND_VAR: u8 = 14;
const KIND_DATASEC: u8 = 15;
const KIND_FLOAT: u8 = 16;
const KIND_DECL_TAG: u8 = 17;
const KIND_TYPE_TAG: u8 = 18;
const KIND_ENUM64: u8 = 19;

#[derive(Debug)]
pub enum BtfError {
    TooShort,
    BadMagic(u16),
    BadVersion(u8),
    Truncated(&'static str),
    UnknownKind(u8),
    Io(std::io::Error),
}

impl fmt::Display for BtfError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            BtfError::TooShort => write!(f, "BTF 数据长度不足，无法解析"),
            BtfError::BadMagic(magic) => write!(f, "BTF 魔数错误：0x{magic:04x}"),
            BtfError::BadVersion(version) => write!(f, "BTF 版本不受支持：{version}"),
            BtfError::Truncated(section) => write!(f, "BTF {section} 段被截断"),
            BtfError::UnknownKind(kind) => write!(f, "BTF 类型 kind={kind} 未知"),
            BtfError::Io(error) => write!(f, "读取 BTF 失败：{error}"),
        }
    }
}

impl std::error::Error for BtfError {}

impl From<std::io::Error> for BtfError {
    fn from(error: std::io::Error) -> Self {
        BtfError::Io(error)
    }
}

/// 原始成员记录（字符串偏移尚未解析）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MemberRaw {
    pub name_off: u32,
    pub type_id: u32,
    pub raw_offset: u32,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Entry {
    pub name_off: u32,
    pub kind: u8,
    pub kind_flag: bool,
    pub vlen: u32,
    pub size_or_type: u32,
    pub members: Vec<MemberRaw>,
}

/// 解析后的成员信息。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Member {
    pub name: String,
    pub type_id: u32,
    pub bit_offset: u32,
    pub bit_size: Option<u32>,
    pub byte_offset: u32,
}

#[derive(Debug, Clone)]
pub struct Btf {
    entries: Vec<Entry>,
    strings: Vec<u8>,
}

impl Btf {
    pub fn parse(bytes: &[u8]) -> Result<Btf, BtfError> {
        if bytes.len() < HEADER_LEN {
            return Err(BtfError::TooShort);
        }
        let magic = u16::from_le_bytes([bytes[0], bytes[1]]);
        if magic != BTF_MAGIC {
            return Err(BtfError::BadMagic(magic));
        }
        let version = bytes[2];
        if version == 0 {
            return Err(BtfError::BadVersion(version));
        }
        let hdr_len = read_u32(bytes, 4)? as usize;
        let type_off = read_u32(bytes, 8)? as usize;
        let type_len = read_u32(bytes, 12)? as usize;
        let str_off = read_u32(bytes, 16)? as usize;
        let str_len = read_u32(bytes, 20)? as usize;

        if hdr_len < HEADER_LEN || hdr_len > bytes.len() {
            return Err(BtfError::Truncated("header"));
        }
        let types_start = hdr_len
            .checked_add(type_off)
            .ok_or(BtfError::Truncated("type section"))?;
        let types_end = types_start
            .checked_add(type_len)
            .ok_or(BtfError::Truncated("type section"))?;
        let strings_start = hdr_len
            .checked_add(str_off)
            .ok_or(BtfError::Truncated("string section"))?;
        let strings_end = strings_start
            .checked_add(str_len)
            .ok_or(BtfError::Truncated("string section"))?;
        if types_end > bytes.len() {
            return Err(BtfError::Truncated("type section"));
        }
        if strings_end > bytes.len() {
            return Err(BtfError::Truncated("string section"));
        }

        let strings = bytes[strings_start..strings_end].to_vec();
        let mut entries = Vec::new();
        let mut cursor = types_start;
        while cursor + 12 <= types_end {
            let name_off = read_u32(bytes, cursor)?;
            let info = read_u32(bytes, cursor + 4)?;
            let size_or_type = read_u32(bytes, cursor + 8)?;
            let vlen = info & 0xffff;
            let kind = ((info >> 24) & 0x1f) as u8;
            let kind_flag = (info >> 31) != 0;
            let mut next = cursor + 12;
            let mut members = Vec::new();

            match kind {
                KIND_INT | KIND_VAR | KIND_DECL_TAG => {
                    next += 4;
                }
                KIND_ARRAY => {
                    next += 12;
                }
                KIND_STRUCT | KIND_UNION => {
                    let needed = 12usize.saturating_mul(vlen as usize);
                    if next + needed > types_end {
                        return Err(BtfError::Truncated("struct members"));
                    }
                    for index in 0..vlen as usize {
                        let base = next + index * 12;
                        members.push(MemberRaw {
                            name_off: read_u32(bytes, base)?,
                            type_id: read_u32(bytes, base + 4)?,
                            raw_offset: read_u32(bytes, base + 8)?,
                        });
                    }
                    next += needed;
                }
                KIND_ENUM => {
                    next += 8usize.saturating_mul(vlen as usize);
                }
                KIND_FUNC_PROTO => {
                    next += 8usize.saturating_mul(vlen as usize);
                }
                KIND_DATASEC | KIND_ENUM64 => {
                    next += 12usize.saturating_mul(vlen as usize);
                }
                KIND_PTR
                | KIND_FWD
                | KIND_TYPEDEF
                | KIND_VOLATILE
                | KIND_CONST
                | KIND_RESTRICT
                | KIND_FUNC
                | KIND_FLOAT
                | KIND_TYPE_TAG => {}
                other => return Err(BtfError::UnknownKind(other)),
            }

            if next > types_end {
                return Err(BtfError::Truncated("type entry"));
            }
            entries.push(Entry {
                name_off,
                kind,
                kind_flag,
                vlen,
                size_or_type,
                members,
            });
            cursor = next;
        }

        Ok(Btf { entries, strings })
    }

    pub fn from_file(path: &Path) -> Result<Btf, BtfError> {
        let bytes = fs::read(path)?;
        Btf::parse(&bytes)
    }

    pub fn type_count(&self) -> usize {
        self.entries.len()
    }

    pub fn entries(&self) -> &[Entry] {
        &self.entries
    }

    /// 读取字符串表中的 C 字符串（offset 0 为空串）。
    pub fn str_at(&self, offset: u32) -> Option<String> {
        let start = offset as usize;
        if start >= self.strings.len() {
            return None;
        }
        let rest = &self.strings[start..];
        let end = rest.iter().position(|byte| *byte == 0).unwrap_or(rest.len());
        Some(String::from_utf8_lossy(&rest[..end]).into_owned())
    }

    pub fn name_of(&self, entry: &Entry) -> Option<String> {
        self.str_at(entry.name_off)
    }

    /// 按名字查找 struct/union 类型。
    pub fn find_struct(&self, name: &str) -> Option<&Entry> {
        self.entries.iter().find(|entry| {
            matches!(entry.kind, KIND_STRUCT | KIND_UNION)
                && self.str_at(entry.name_off).as_deref() == Some(name)
        })
    }

    /// 解析一个 struct 的全部成员。
    pub fn struct_members(&self, struct_name: &str) -> Option<Vec<Member>> {
        let entry = self.find_struct(struct_name)?;
        let mut members = Vec::with_capacity(entry.members.len());
        for raw in &entry.members {
            members.push(self.decode_member(raw, entry.kind_flag));
        }
        Some(members)
    }

    /// 查找 struct 成员，返回位偏移与字节偏移。
    pub fn member(&self, struct_name: &str, member_name: &str) -> Option<Member> {
        let entry = self.find_struct(struct_name)?;
        for raw in &entry.members {
            let decoded = self.decode_member(raw, entry.kind_flag);
            if decoded.name == member_name {
                return Some(decoded);
            }
        }
        None
    }

    fn decode_member(&self, raw: &MemberRaw, kind_flag: bool) -> Member {
        let (bit_offset, bit_size) = if kind_flag {
            (raw.raw_offset & 0x00ff_ffff, Some(raw.raw_offset >> 24))
        } else {
            (raw.raw_offset, None)
        };
        Member {
            name: self.str_at(raw.name_off).unwrap_or_default(),
            type_id: raw.type_id,
            bit_offset,
            bit_size,
            byte_offset: bit_offset / 8,
        }
    }
}

/// 结构体成员偏移（同时给出字节与位）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct StructOffset {
    pub byte_offset: u32,
    pub bit_offset: u32,
}

/// 从 BTF 文件读取 ahci_port_priv.rx_fis 偏移。
pub fn rx_fis_offset(btf_path: &Path) -> Result<Option<StructOffset>, BtfError> {
    let btf = Btf::from_file(btf_path)?;
    Ok(rx_fis_offset_from(&btf))
}

pub fn rx_fis_offset_from(btf: &Btf) -> Option<StructOffset> {
    btf.member(crate::RX_FIS_STRUCT, crate::RX_FIS_MEMBER)
        .map(|member| StructOffset {
            byte_offset: member.byte_offset,
            bit_offset: member.bit_offset,
        })
}

fn read_u32(bytes: &[u8], offset: usize) -> Result<u32, BtfError> {
    if offset + 4 > bytes.len() {
        return Err(BtfError::Truncated("u32 field"));
    }
    Ok(u32::from_le_bytes([
        bytes[offset],
        bytes[offset + 1],
        bytes[offset + 2],
        bytes[offset + 3],
    ]))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 构造一个只含少数类型的最小 BTF 镜像。
    struct Builder {
        types: Vec<u8>,
        strings: Vec<u8>,
        names: Vec<(String, u32)>,
    }

    impl Builder {
        fn new() -> Self {
            Builder {
                types: Vec::new(),
                // 字符串表必须以空字符串开头。
                strings: vec![0],
                names: vec![(String::new(), 0)],
            }
        }

        fn intern(&mut self, name: &str) -> u32 {
            if let Some((_, offset)) = self.names.iter().find(|(text, _)| text == name) {
                return *offset;
            }
            let offset = self.strings.len() as u32;
            self.strings.extend_from_slice(name.as_bytes());
            self.strings.push(0);
            self.names.push((name.to_string(), offset));
            offset
        }

        fn push_type(&mut self, name: &str, kind: u8, kind_flag: bool, vlen: u32, size_or_type: u32) {
            let name_off = self.intern(name);
            self.types.extend_from_slice(&name_off.to_le_bytes());
            let mut info = (vlen & 0xffff) | ((kind as u32) << 24);
            if kind_flag {
                info |= 1 << 31;
            }
            self.types.extend_from_slice(&info.to_le_bytes());
            self.types.extend_from_slice(&size_or_type.to_le_bytes());
            // INT 类型在 12 字节头之后还有 4 字节编码信息，必须补齐否则解析错位。
            if kind == KIND_INT {
                self.types.extend_from_slice(&[0u8; 4]);
            }
        }

        fn push_member(&mut self, name: &str, type_id: u32, raw_offset: u32) {
            let name_off = self.intern(name);
            self.types.extend_from_slice(&name_off.to_le_bytes());
            self.types.extend_from_slice(&type_id.to_le_bytes());
            self.types.extend_from_slice(&raw_offset.to_le_bytes());
        }

        fn finish(self) -> Vec<u8> {
            let type_len = self.types.len() as u32;
            let str_len = self.strings.len() as u32;
            let mut out = Vec::new();
            out.extend_from_slice(&BTF_MAGIC.to_le_bytes());
            out.push(1); // version
            out.push(0); // flags
            out.extend_from_slice(&(HEADER_LEN as u32).to_le_bytes());
            out.extend_from_slice(&0u32.to_le_bytes()); // type_off
            out.extend_from_slice(&type_len.to_le_bytes());
            out.extend_from_slice(&type_len.to_le_bytes()); // str_off（紧随类型段）
            out.extend_from_slice(&str_len.to_le_bytes());
            out.extend_from_slice(&self.types);
            out.extend_from_slice(&self.strings);
            out
        }
    }

    fn build_ahci_btf() -> Vec<u8> {
        let mut builder = Builder::new();
        // type 1: int
        builder.push_type("int", KIND_INT, false, 0, 4);
        // type 2: ptr -> int
        builder.push_type("", KIND_PTR, false, 0, 1);
        // type 3: struct ahci_port_priv，含 lock 与 rx_fis
        builder.push_type("ahci_port_priv", KIND_STRUCT, false, 2, 0x100);
        builder.push_member("lock", 2, 0);
        builder.push_member("rx_fis", 2, 128 * 8);
        builder.finish()
    }

    #[test]
    fn parses_struct_member_offsets() {
        let bytes = build_ahci_btf();
        let btf = Btf::parse(&bytes).expect("应能解析");
        assert_eq!(btf.type_count(), 3);
        assert_eq!(btf.str_at(0).as_deref(), Some(""));

        let member = btf.member("ahci_port_priv", "rx_fis").expect("应有 rx_fis");
        assert_eq!(member.bit_offset, 1024);
        assert_eq!(member.byte_offset, 128);
        assert_eq!(member.bit_size, None);

        let members = btf.struct_members("ahci_port_priv").expect("应有成员");
        assert_eq!(members.len(), 2);
        assert_eq!(members[0].name, "lock");
        assert_eq!(members[1].name, "rx_fis");

        let offset = rx_fis_offset_from(&btf).expect("应得到偏移");
        assert_eq!(offset.byte_offset, 128);
        assert_eq!(offset.bit_offset, 1024);
    }

    #[test]
    fn decodes_bitfield_members() {
        let mut builder = Builder::new();
        builder.push_type("int", KIND_INT, false, 0, 4);
        // kind_flag=true 时，offset 高 8 位是位宽，低 24 位是位偏移。
        builder.push_type("packed", KIND_STRUCT, true, 1, 4);
        builder.push_member("flag", 1, (3 << 24) | 5);
        let bytes = builder.finish();

        let btf = Btf::parse(&bytes).expect("应能解析");
        let member = btf.member("packed", "flag").expect("应有 flag");
        assert_eq!(member.bit_offset, 5);
        assert_eq!(member.bit_size, Some(3));
        assert_eq!(member.byte_offset, 0);
    }

    #[test]
    fn rejects_bad_magic() {
        let mut bytes = build_ahci_btf();
        bytes[0] = 0;
        bytes[1] = 0;
        match Btf::parse(&bytes) {
            Err(BtfError::BadMagic(magic)) => assert_eq!(magic, 0),
            other => panic!("期望 BadMagic，实际 {other:?}"),
        }
    }

    #[test]
    fn rejects_truncated_sections() {
        let bytes = build_ahci_btf();
        let truncated = &bytes[..bytes.len() - 2];
        match Btf::parse(truncated) {
            Err(BtfError::Truncated(_)) => {}
            other => panic!("期望 Truncated，实际 {other:?}"),
        }
        assert!(Btf::parse(&bytes[..10]).is_err());
    }

    #[test]
    fn missing_struct_or_member_returns_none() {
        let btf = Btf::parse(&build_ahci_btf()).expect("应能解析");
        assert!(btf.member("ahci_port_priv", "nope").is_none());
        assert!(btf.member("no_such_struct", "rx_fis").is_none());
        assert!(btf.find_struct("no_such_struct").is_none());
    }

    #[test]
    fn rx_fis_offset_reports_missing_btf() {
        let path = std::env::temp_dir().join("smr-missing-btf-file");
        let _ = fs::remove_file(&path);
        match rx_fis_offset(&path) {
            Err(BtfError::Io(_)) => {}
            other => panic!("期望 Io 错误，实际 {other:?}"),
        }
    }
}
