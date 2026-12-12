use std::ffi::OsString;
use std::path::{Path, PathBuf};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::UnixStream;

use crate::libs::api::{Console, RuntimeSpec};
use crate::libs::error::AgentError;

pub const QMP_TIMEOUT: Duration = Duration::from_secs(10);
pub const PROCESS_PREFIX: &str = "naos-";
pub const SESSION_FW_CFG: &str = "opt/naos/session";
pub const MCP_PORT: &str = "naos.mcp";
pub const CONTROL_PORT: &str = "naos.ctl";
pub const WORKSPACE_TAG: &str = "naos-workspace";
pub const SECRETS_TAG: &str = "naos-secrets";
pub const UPPER_SERIAL: &str = "naos-upper";
const SANDBOX: &str = "on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny";

/// How the guest sees the Run's workspace: `rw` gets an upper disk to write into.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WorkspaceMode {
    ReadOnly,
    ReadWrite,
}

#[derive(Debug, Clone)]
pub struct VmPaths {
    pub dir: PathBuf,
}

impl VmPaths {
    pub fn new(dir: PathBuf) -> Self {
        Self { dir }
    }

    pub fn meta(&self) -> PathBuf {
        self.dir.join("vm.json")
    }

    pub fn session(&self) -> PathBuf {
        self.dir.join("session.json")
    }

    pub fn overlay(&self) -> PathBuf {
        self.dir.join("overlay.qcow2")
    }

    pub fn qmp(&self) -> PathBuf {
        self.dir.join("qmp.sock")
    }

    pub fn console(&self) -> PathBuf {
        self.dir.join("console.sock")
    }

    pub fn console_log(&self) -> PathBuf {
        self.dir.join("console.log")
    }

    pub fn mcp(&self) -> PathBuf {
        self.dir.join("mcp.sock")
    }

    pub fn control(&self) -> PathBuf {
        self.dir.join("control.sock")
    }

    pub fn boot_log(&self) -> PathBuf {
        self.dir.join("boot.log")
    }

    pub fn qemu_log(&self) -> PathBuf {
        self.dir.join("qemu.log")
    }

    pub fn fs_socket(&self) -> PathBuf {
        self.dir.join("fs.sock")
    }

    pub fn secrets_socket(&self) -> PathBuf {
        self.dir.join("secrets.sock")
    }

    /// Where the runner hands the values over; QEMU never opens it.
    pub fn secrets_control(&self) -> PathBuf {
        self.dir.join("values.sock")
    }

    pub fn secrets_log(&self) -> PathBuf {
        self.dir.join("secrets.log")
    }

    pub fn upper(&self) -> PathBuf {
        self.dir.join("upper.img")
    }

    pub fn virtiofsd_log(&self) -> PathBuf {
        self.dir.join("virtiofsd.log")
    }

    pub fn diff(&self) -> PathBuf {
        self.dir.join("diff.json")
    }

    pub fn merge(&self) -> PathBuf {
        self.dir.join("merge")
    }

    pub fn checkpoints(&self) -> PathBuf {
        self.dir.join("checkpoints")
    }

    /// The copy of the upper disk one checkpoint took, and the diff collected from it.
    pub fn checkpoint(&self, seq: u64) -> PathBuf {
        self.checkpoints().join(seq.to_string())
    }

    pub fn checkpoint_upper(&self, seq: u64) -> PathBuf {
        self.checkpoint(seq).join("upper.img")
    }

    pub fn checkpoint_diff(&self, seq: u64) -> PathBuf {
        self.checkpoint(seq).join("diff.json")
    }

    /// Kept under the Run's merge directory, so the archive takes it along.
    pub fn checkpoint_merge(&self, seq: u64) -> PathBuf {
        self.merge().join("checkpoints").join(seq.to_string())
    }
}

/// The complete QEMU command line: every device and host path the guest can reach is listed here.
#[allow(clippy::too_many_arguments)]
pub fn argv(
    vm_id: &str,
    base: &Path,
    paths: &VmPaths,
    runtime: &RuntimeSpec,
    workspace: Option<WorkspaceMode>,
    model_cid: Option<u32>,
    secrets: bool,
    console: Console,
) -> Vec<OsString> {
    let text = |path: PathBuf| path.to_string_lossy().into_owned();
    // vhost-user-fs maps guest memory into its server, so the RAM has to be a shared memfd.
    let shared = workspace.is_some() || secrets;
    let machine = if shared {
        "q35,memory-backend=mem"
    } else {
        "q35"
    };
    let mut args: Vec<String> = vec![
        "-name".into(),
        format!("{PROCESS_PREFIX}{vm_id}"),
        "-nodefaults".into(),
        "-no-user-config".into(),
        "-machine".into(),
        machine.into(),
        "-accel".into(),
        "kvm".into(),
        "-cpu".into(),
        "host".into(),
        "-smp".into(),
        runtime.cpu.to_string(),
        "-m".into(),
        format!("{}M", runtime.memory_mib),
        "-display".into(),
        "none".into(),
        "-nic".into(),
        "none".into(),
        "-sandbox".into(),
        SANDBOX.into(),
        "-blockdev".into(),
        json!({
            "driver": "file", "node-name": "base-file",
            "filename": base.to_string_lossy(), "read-only": true,
        })
        .to_string(),
        "-blockdev".into(),
        json!({
            "driver": "qcow2", "node-name": "base", "file": "base-file",
            "backing": null, "read-only": true,
        })
            .to_string(),
        "-blockdev".into(),
        json!({ "driver": "file", "node-name": "overlay-file", "filename": text(paths.overlay()) })
            .to_string(),
        "-blockdev".into(),
        json!({ "driver": "qcow2", "node-name": "disk", "file": "overlay-file", "backing": "base" })
            .to_string(),
        "-device".into(),
        "virtio-blk-pci,drive=disk".into(),
        "-chardev".into(),
        format!(
            "socket,id=console,path={},server=on,wait=off,logfile={},logappend=on",
            text(paths.console()),
            text(paths.console_log())
        ),
        "-serial".into(),
        match console {
            Console::TtyS0 => "chardev:console".into(),
            // Holds ttyS0 so the boot log stays on ttyS1, where the kernel writes.
            Console::Hvc0 => "null".into(),
        },
        "-device".into(),
        "virtio-serial-pci,id=naos-serial".into(),
        "-chardev".into(),
        format!("socket,id=mcp,path={},server=on,wait=off", text(paths.mcp())),
        "-device".into(),
        format!("virtserialport,bus=naos-serial.0,chardev=mcp,name={MCP_PORT}"),
        "-chardev".into(),
        format!(
            "socket,id=control,path={},server=on,wait=off",
            text(paths.control())
        ),
        "-device".into(),
        format!("virtserialport,bus=naos-serial.0,chardev=control,name={CONTROL_PORT}"),
        "-chardev".into(),
        format!("file,id=boot,path={}", text(paths.boot_log())),
        "-serial".into(),
        "chardev:boot".into(),
        "-qmp".into(),
        format!("unix:{},server=on,wait=off", text(paths.qmp())),
        "-fw_cfg".into(),
        format!("name={SESSION_FW_CFG},file={}", text(paths.session())),
    ];
    if console == Console::Hvc0 {
        args.extend([
            "-device".into(),
            "virtconsole,bus=naos-serial.0,chardev=console".into(),
        ]);
    }
    if shared {
        args.extend([
            "-object".into(),
            format!(
                "memory-backend-memfd,id=mem,size={}M,share=on",
                runtime.memory_mib
            ),
        ]);
    }
    if secrets {
        args.extend([
            "-chardev".into(),
            format!("socket,id=secrets,path={}", text(paths.secrets_socket())),
            "-device".into(),
            format!("vhost-user-fs-pci,chardev=secrets,tag={SECRETS_TAG}"),
        ]);
    }
    if let Some(mode) = workspace {
        args.extend([
            "-chardev".into(),
            format!("socket,id=workspace,path={}", text(paths.fs_socket())),
            "-device".into(),
            format!("vhost-user-fs-pci,chardev=workspace,tag={WORKSPACE_TAG}"),
        ]);
        if mode == WorkspaceMode::ReadWrite {
            args.extend([
                "-blockdev".into(),
                json!({ "driver": "file", "node-name": "upper-file", "filename": text(paths.upper()) })
                    .to_string(),
                "-blockdev".into(),
                json!({ "driver": "raw", "node-name": "upper", "file": "upper-file" }).to_string(),
                "-device".into(),
                format!("virtio-blk-pci,drive=upper,serial={UPPER_SERIAL}"),
            ]);
        }
    }
    // The model gateway: each guest connection is its own vsock stream to the runner.
    if let Some(cid) = model_cid {
        args.extend(["-device".into(), format!("vhost-vsock-pci,guest-cid={cid}")]);
    }
    args.into_iter().map(OsString::from).collect()
}

pub async fn qmp(socket: &Path, command: &str) -> Result<(), AgentError> {
    execute(socket, command, Value::Null).await.map(drop)
}

/// What QEMU says the VM is doing: `running`, `paused` after a `stop`, or another run state.
pub async fn status(socket: &Path) -> Result<String, AgentError> {
    let answer = execute(socket, "query-status", Value::Null).await?;
    answer["status"]
        .as_str()
        .map(str::to_owned)
        .ok_or_else(|| AgentError::Runtime(format!("qmp query-status answered {answer}")))
}

/// Runs one QMP command with its arguments and returns what it answered.
pub async fn execute(socket: &Path, command: &str, arguments: Value) -> Result<Value, AgentError> {
    tokio::time::timeout(QMP_TIMEOUT, session(socket, command, arguments))
        .await
        .map_err(|_| AgentError::Runtime(format!("qmp {command} timed out")))?
}

async fn session(socket: &Path, command: &str, arguments: Value) -> Result<Value, AgentError> {
    let stream = UnixStream::connect(socket).await?;
    let (read, mut write) = stream.into_split();
    let mut lines = BufReader::new(read).lines();
    lines.next_line().await?;
    let mut answer = Value::Null;
    for (execute, arguments) in [("qmp_capabilities", Value::Null), (command, arguments)] {
        let mut request = json!({ "execute": execute });
        if !arguments.is_null() {
            request["arguments"] = arguments;
        }
        write.write_all(format!("{request}\n").as_bytes()).await?;
        answer = loop {
            let line = lines
                .next_line()
                .await?
                .ok_or_else(|| AgentError::Runtime(format!("qmp closed during {execute}")))?;
            let reply: Value = serde_json::from_str(&line)
                .map_err(|err| AgentError::Runtime(format!("qmp reply: {err}")))?;
            if let Some(answer) = reply.get("return") {
                break answer.clone();
            }
            if let Some(error) = reply.get("error") {
                return Err(AgentError::Runtime(format!("qmp {execute}: {error}")));
            }
        };
    }
    Ok(answer)
}

#[cfg(test)]
mod tests;
