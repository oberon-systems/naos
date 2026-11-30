use std::ffi::CStr;
use std::io;
use std::sync::Arc;
use std::time::Duration;

use fuse_backend_rs::abi::fuse_abi::{
    stat64, Attr, CreateIn, FsOptions, OpenOptions, SetattrValid,
};
use fuse_backend_rs::api::filesystem::{
    Context, DirEntry, Entry, FileSystem, ZeroCopyReader, ZeroCopyWriter,
};
use nix::libc;

use super::Store;

pub const ROOT: u64 = 1;
const FIRST: u64 = 2;
// The uid and gid of `naos` in the guest.
const OWNER: u32 = 1000;
// Nothing is cached in the guest, so a value that changes or goes away does so at once.
const UNCACHED: Duration = Duration::ZERO;

pub struct SecretFs(pub Arc<Store>);

fn refuse<T>(code: i32) -> io::Result<T> {
    Err(io::Error::from_raw_os_error(code))
}

impl SecretFs {
    fn name(&self, inode: u64) -> io::Result<&str> {
        let index = inode
            .checked_sub(FIRST)
            .and_then(|at| usize::try_from(at).ok());
        match index.and_then(|at| self.0.names.get(at)) {
            Some(name) => Ok(name),
            None if inode == ROOT => refuse(libc::EISDIR),
            None => refuse(libc::ENOENT),
        }
    }

    fn attr(&self, inode: u64) -> io::Result<stat64> {
        let attr = if inode == ROOT {
            Attr {
                mode: libc::S_IFDIR | 0o555,
                nlink: 2,
                ..Attr::default()
            }
        } else {
            let name = self.name(inode)?;
            Attr {
                mode: libc::S_IFREG | 0o400,
                nlink: 1,
                uid: OWNER,
                gid: OWNER,
                size: self.0.read(name, <[u8]>::len).unwrap_or(0) as u64,
                ..Attr::default()
            }
        };
        Ok(Attr { ino: inode, ..attr }.into())
    }

    pub fn bytes(&self, inode: u64, offset: u64, size: u32) -> io::Result<Vec<u8>> {
        self.0.read(self.name(inode)?, |value| {
            let from = usize::try_from(offset).map_or(value.len(), |at| at.min(value.len()));
            let to = from.saturating_add(size as usize).min(value.len());
            value[from..to].to_vec()
        })
    }
}

impl FileSystem for SecretFs {
    type Inode = u64;
    type Handle = u64;

    fn init(&self, _: FsOptions) -> io::Result<FsOptions> {
        Ok(FsOptions::empty())
    }

    fn lookup(&self, _: &Context, parent: u64, name: &CStr) -> io::Result<Entry> {
        if parent != ROOT {
            return refuse(libc::ENOTDIR);
        }
        let names = &self.0.names;
        let Some(at) = names.iter().position(|n| n.as_bytes() == name.to_bytes()) else {
            return refuse(libc::ENOENT);
        };
        let inode = FIRST + at as u64;
        Ok(Entry {
            inode,
            generation: 0,
            attr: self.attr(inode)?,
            attr_flags: 0,
            attr_timeout: UNCACHED,
            entry_timeout: UNCACHED,
        })
    }

    fn getattr(&self, _: &Context, inode: u64, _: Option<u64>) -> io::Result<(stat64, Duration)> {
        Ok((self.attr(inode)?, UNCACHED))
    }

    fn open(
        &self,
        _: &Context,
        inode: u64,
        flags: u32,
        _: u32,
    ) -> io::Result<(Option<u64>, OpenOptions, Option<u32>)> {
        let name = self.name(inode)?;
        let writes = (libc::O_ACCMODE | libc::O_TRUNC | libc::O_APPEND) as u32;
        if flags & writes != libc::O_RDONLY as u32 {
            return refuse(libc::EROFS);
        }
        self.0.read(name, |_| ())?;
        self.0.opened(name);
        Ok((Some(0), OpenOptions::DIRECT_IO, None))
    }

    fn read(
        &self,
        _: &Context,
        inode: u64,
        _: u64,
        w: &mut dyn ZeroCopyWriter,
        size: u32,
        offset: u64,
        _: Option<u64>,
        _: u32,
    ) -> io::Result<usize> {
        let bytes = self.bytes(inode, offset, size)?;
        w.write_all(&bytes)?;
        Ok(bytes.len())
    }

    fn release(
        &self,
        _: &Context,
        _: u64,
        _: u32,
        _: u64,
        _: bool,
        _: bool,
        _: Option<u64>,
    ) -> io::Result<()> {
        Ok(())
    }

    fn readdir(
        &self,
        _: &Context,
        inode: u64,
        _: u64,
        _: u32,
        offset: u64,
        add: &mut dyn FnMut(DirEntry) -> io::Result<usize>,
    ) -> io::Result<()> {
        if inode != ROOT {
            return refuse(libc::ENOTDIR);
        }
        for (at, name) in (0_u64..).zip(&self.0.names) {
            if at < offset {
                continue;
            }
            let entry = DirEntry {
                ino: FIRST + at,
                offset: at + 1,
                type_: u32::from(libc::DT_REG),
                name: name.as_bytes(),
            };
            if add(entry)? == 0 {
                break;
            }
        }
        Ok(())
    }

    fn setattr(
        &self,
        _: &Context,
        _: u64,
        _: stat64,
        _: Option<u64>,
        _: SetattrValid,
    ) -> io::Result<(stat64, Duration)> {
        refuse(libc::EROFS)
    }

    fn symlink(&self, _: &Context, _: &CStr, _: u64, _: &CStr) -> io::Result<Entry> {
        refuse(libc::EROFS)
    }

    fn mknod(&self, _: &Context, _: u64, _: &CStr, _: u32, _: u32, _: u32) -> io::Result<Entry> {
        refuse(libc::EROFS)
    }

    fn mkdir(&self, _: &Context, _: u64, _: &CStr, _: u32, _: u32) -> io::Result<Entry> {
        refuse(libc::EROFS)
    }

    fn unlink(&self, _: &Context, _: u64, _: &CStr) -> io::Result<()> {
        refuse(libc::EROFS)
    }

    fn rmdir(&self, _: &Context, _: u64, _: &CStr) -> io::Result<()> {
        refuse(libc::EROFS)
    }

    fn rename(&self, _: &Context, _: u64, _: &CStr, _: u64, _: &CStr, _: u32) -> io::Result<()> {
        refuse(libc::EROFS)
    }

    fn link(&self, _: &Context, _: u64, _: u64, _: &CStr) -> io::Result<Entry> {
        refuse(libc::EROFS)
    }

    fn create(
        &self,
        _: &Context,
        _: u64,
        _: &CStr,
        _: CreateIn,
    ) -> io::Result<(Entry, Option<u64>, OpenOptions, Option<u32>)> {
        refuse(libc::EROFS)
    }

    fn write(
        &self,
        _: &Context,
        _: u64,
        _: u64,
        _: &mut dyn ZeroCopyReader,
        _: u32,
        _: u64,
        _: Option<u64>,
        _: bool,
        _: u32,
        _: u32,
    ) -> io::Result<usize> {
        refuse(libc::EROFS)
    }

    fn fallocate(&self, _: &Context, _: u64, _: u64, _: u32, _: u64, _: u64) -> io::Result<()> {
        refuse(libc::EROFS)
    }

    fn setxattr(&self, _: &Context, _: u64, _: &CStr, _: &[u8], _: u32) -> io::Result<()> {
        refuse(libc::EROFS)
    }

    fn removexattr(&self, _: &Context, _: u64, _: &CStr) -> io::Result<()> {
        refuse(libc::EROFS)
    }
}
