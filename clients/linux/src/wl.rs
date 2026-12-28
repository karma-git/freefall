//! Zero-dependency Wayland client for compositors supporting wlroots protocols.
//!
//! Provides:
//! - [`WlrCapture`]: `zwlr_screencopy_manager_v1` + `zxdg_output_manager_v1` + `wl_shm`
//!   full-output screen capture (used when `FREEFALL_WAYLAND_CAPTURE=wlr` or when
//!   the xdg-desktop-portal ScreenCast picker fails on compositors with wlroots
//!   screencopy).
//! - [`WlrInput`]: `zwlr_virtual_pointer_v1` + `zwp_virtual_keyboard_v1` drive-mode
//!   input backend (used on wlroots/Hyprland/Sway when the `RemoteDesktop` portal
//!   is unavailable or declines input).

use std::env;
use std::ffi::c_void;
use std::fs::File;
use std::io::{Read, Seek, SeekFrom, Write};
use std::os::fd::{AsRawFd, FromRawFd, RawFd};
use std::os::unix::net::UnixStream;
use std::path::PathBuf;
use std::time::{Duration, Instant};

use freefall_client_core::backend::{Capture, Frame, Input};
use freefall_client_core::plan::{Held, PlannedEvent};
use freefall_client_core::privacy::{CapturePlan, TargetBinding, WindowInfo};
use freefall_client_core::protocol::{DisplayInfo, Mode};

use crate::input::{self, Op};
use crate::keysyms;
use crate::pixels::{self, Canvas, PixelFormat};

const WL_DISPLAY_ID: u32 = 1;
const WL_DISPLAY_SYNC: u16 = 0;
const WL_DISPLAY_GET_REGISTRY: u16 = 1;
const WL_DISPLAY_ERROR_EVENT: u16 = 0;
const WL_DISPLAY_DELETE_ID_EVENT: u16 = 1;

const WL_CALLBACK_DONE_EVENT: u16 = 0;

const WL_REGISTRY_BIND: u16 = 0;
const WL_REGISTRY_GLOBAL_EVENT: u16 = 0;
const WL_REGISTRY_GLOBAL_REMOVE_EVENT: u16 = 1;

const WL_SHM_CREATE_POOL: u16 = 0;
const WL_SHM_POOL_CREATE_BUFFER: u16 = 0;
const WL_SHM_POOL_DESTROY: u16 = 1;
const WL_BUFFER_DESTROY: u16 = 0;

const WL_OUTPUT_RELEASE: u16 = 0;
const WL_OUTPUT_GEOMETRY_EVENT: u16 = 0;
const WL_OUTPUT_MODE_EVENT: u16 = 1;

const ZXDG_OUTPUT_MGR_GET_XDG_OUTPUT: u16 = 1;
const ZXDG_OUTPUT_DESTROY: u16 = 0;
const ZXDG_OUTPUT_LOGICAL_POS_EVENT: u16 = 0;
const ZXDG_OUTPUT_LOGICAL_SIZE_EVENT: u16 = 1;

const ZWLR_SCREENCOPY_MGR_CAPTURE_OUTPUT: u16 = 0;
const ZWLR_SCREENCOPY_FRAME_COPY: u16 = 0;
const ZWLR_SCREENCOPY_FRAME_DESTROY: u16 = 1;
const ZWLR_SCREENCOPY_FRAME_BUFFER_EVENT: u16 = 0;
const ZWLR_SCREENCOPY_FRAME_FLAGS_EVENT: u16 = 1;
const ZWLR_SCREENCOPY_FRAME_READY_EVENT: u16 = 2;
const ZWLR_SCREENCOPY_FRAME_FAILED_EVENT: u16 = 3;
const ZWLR_SCREENCOPY_FRAME_BUFFER_DONE_EVENT: u16 = 6;
const SCREENCOPY_Y_INVERT: u32 = 1;

const ZWLR_VPOINTER_MGR_CREATE: u16 = 0;
const ZWLR_VPOINTER_MGR_CREATE_WITH_OUTPUT: u16 = 2;
const ZWLR_VPOINTER_MOTION_ABS: u16 = 1;
const ZWLR_VPOINTER_BUTTON: u16 = 2;
const ZWLR_VPOINTER_AXIS: u16 = 3;
const ZWLR_VPOINTER_FRAME: u16 = 4;
const ZWLR_VPOINTER_AXIS_SOURCE: u16 = 5;
const ZWLR_VPOINTER_AXIS_DISCRETE: u16 = 7;

const ZWP_VKBD_MGR_CREATE: u16 = 0;
const ZWP_VKBD_KEYMAP: u16 = 0;
const ZWP_VKBD_KEY: u16 = 1;
const ZWP_VKBD_MODIFIERS: u16 = 2;

const XKB_KEYMAP_FORMAT_TEXT_V1: u32 = 1;
const MOD_SHIFT: u32 = 1 << 0;
const MOD_LOCK: u32 = 1 << 1;
const MOD_CTRL: u32 = 1 << 2;
const MOD_ALT: u32 = 1 << 3;
const MOD_SUPER: u32 = 1 << 6;

const KEY_LEFTSHIFT: u32 = 42;
const KEY_EXTRA_UNICODE: u32 = 239;

const SOL_SOCKET: i32 = 1;
const SCM_RIGHTS: i32 = 1;
const MFD_CLOEXEC: u32 = 1;

#[repr(C)]
struct IoVec {
    iov_base: *mut c_void,
    iov_len: usize,
}

#[repr(C)]
struct MsgHdr {
    msg_name: *mut c_void,
    msg_namelen: u32,
    msg_iov: *mut IoVec,
    msg_iovlen: usize,
    msg_control: *mut c_void,
    msg_controllen: usize,
    msg_flags: i32,
}

#[repr(C)]
struct CMsgHdr {
    cmsg_len: usize,
    cmsg_level: i32,
    cmsg_type: i32,
}

unsafe extern "C" {
    fn memfd_create(name: *const i8, flags: u32) -> i32;
    fn sendmsg(sockfd: i32, msg: *const MsgHdr, flags: i32) -> isize;
}

fn create_shm_file(size: usize) -> Result<File, String> {
    let name = c"freefall-wl";
    // SAFETY: valid static C string and flag.
    let fd = unsafe { memfd_create(name.as_ptr(), MFD_CLOEXEC) };
    if fd < 0 {
        return Err(format!("memfd_create failed: {}", std::io::Error::last_os_error()));
    }
    // SAFETY: `fd` is a newly created valid file descriptor owned here.
    let file = unsafe { File::from_raw_fd(fd) };
    file.set_len(size as u64)
        .map_err(|e| format!("memfd set_len failed: {e}"))?;
    Ok(file)
}

fn send_bytes_with_fd(stream: &UnixStream, bytes: &[u8], fd: RawFd) -> Result<(), String> {
    let cmsg_hdr_size = std::mem::size_of::<CMsgHdr>();
    let align = std::mem::size_of::<usize>();
    let payload_size = std::mem::size_of::<RawFd>();
    let cmsg_len = cmsg_hdr_size + payload_size;
    let ctrl_space = (cmsg_len + align - 1) & !(align - 1);
    let mut ctrl = vec![0u8; ctrl_space];
    let hdr = CMsgHdr {
        cmsg_len,
        cmsg_level: SOL_SOCKET,
        cmsg_type: SCM_RIGHTS,
    };
    // SAFETY: `ctrl` has size `ctrl_space >= cmsg_len`, properly aligned for CMsgHdr + RawFd.
    unsafe {
        std::ptr::copy_nonoverlapping(&hdr as *const CMsgHdr as *const u8, ctrl.as_mut_ptr(), cmsg_hdr_size);
        std::ptr::copy_nonoverlapping(
            &fd as *const RawFd as *const u8,
            ctrl.as_mut_ptr().add(cmsg_hdr_size),
            payload_size,
        );
    }

    let mut iov = IoVec {
        iov_base: bytes.as_ptr() as *mut c_void,
        iov_len: bytes.len(),
    };
    let msg = MsgHdr {
        msg_name: std::ptr::null_mut(),
        msg_namelen: 0,
        msg_iov: &mut iov,
        msg_iovlen: 1,
        msg_control: ctrl.as_mut_ptr() as *mut c_void,
        msg_controllen: ctrl_space,
        msg_flags: 0,
    };
    // SAFETY: all pointers inside `msg` remain valid for the duration of `sendmsg`.
    let n = unsafe { sendmsg(stream.as_raw_fd(), &msg, 0) };
    if n < 0 {
        return Err(format!("wayland sendmsg failed: {}", std::io::Error::last_os_error()));
    }
    if n as usize != bytes.len() {
        return Err(format!("short wayland sendmsg ({n} of {} bytes)", bytes.len()));
    }
    Ok(())
}

// ------------------------------------------------------------------ wire codec

struct MsgWriter {
    buf: Vec<u8>,
}

impl MsgWriter {
    fn new(obj_id: u32, opcode: u16) -> Self {
        let mut buf = Vec::with_capacity(32);
        buf.extend_from_slice(&obj_id.to_ne_bytes());
        buf.extend_from_slice(&(opcode as u32).to_ne_bytes()); // patched on finish
        MsgWriter { buf }
    }

    fn u32(mut self, v: u32) -> Self {
        self.buf.extend_from_slice(&v.to_ne_bytes());
        self
    }

    fn i32(mut self, v: i32) -> Self {
        self.buf.extend_from_slice(&v.to_ne_bytes());
        self
    }

    fn fixed(self, v: f64) -> Self {
        self.i32((v * 256.0).round() as i32)
    }

    fn str(mut self, s: &str) -> Self {
        let len_with_nul = s.len() + 1;
        self.buf.extend_from_slice(&(len_with_nul as u32).to_ne_bytes());
        self.buf.extend_from_slice(s.as_bytes());
        self.buf.push(0);
        while !self.buf.len().is_multiple_of(4) {
            self.buf.push(0);
        }
        self
    }

    fn finish(mut self) -> Vec<u8> {
        let size = self.buf.len() as u32;
        let opcode = u32::from_ne_bytes(self.buf[4..8].try_into().unwrap()) & 0xffff;
        let hdr = (size << 16) | opcode;
        self.buf[4..8].copy_from_slice(&hdr.to_ne_bytes());
        self.buf
    }
}

#[derive(Debug)]
struct WireEvent {
    obj_id: u32,
    opcode: u16,
    payload: Vec<u8>,
}

impl WireEvent {
    fn u32(&self, byte_off: usize) -> Result<u32, String> {
        let slice = self
            .payload
            .get(byte_off..byte_off + 4)
            .ok_or("truncated wayland u32 field")?;
        Ok(u32::from_ne_bytes(slice.try_into().unwrap()))
    }

    fn i32(&self, byte_off: usize) -> Result<i32, String> {
        let slice = self
            .payload
            .get(byte_off..byte_off + 4)
            .ok_or("truncated wayland i32 field")?;
        Ok(i32::from_ne_bytes(slice.try_into().unwrap()))
    }

    fn str(&self, byte_off: usize) -> Result<(String, usize), String> {
        let len = self.u32(byte_off)? as usize;
        if len == 0 {
            return Ok((String::new(), byte_off + 4));
        }
        let start = byte_off + 4;
        let end = start + len;
        let bytes = self.payload.get(start..end).ok_or("truncated wayland string")?;
        let text = String::from_utf8_lossy(&bytes[..len.saturating_sub(1)]).into_owned();
        let padded = (len + 3) & !3;
        Ok((text, start + padded))
    }
}

#[derive(Debug, Clone)]
struct Global {
    name: u32,
    interface: String,
    version: u32,
}

#[derive(Debug, Clone)]
struct OutputState {
    id: u32,
    global_name: u32,
    version: u32,
    xdg_id: Option<u32>,
    name: String,
    logical_pos: [i32; 2],
    logical_size: [i32; 2],
    raw_pos: [i32; 2],
    mode_size: [i32; 2],
}

fn destroy_output_messages(outputs: &[OutputState]) -> Vec<Vec<u8>> {
    let mut msgs = Vec::with_capacity(outputs.len() * 2);
    for o in outputs {
        if let Some(xid) = o.xdg_id {
            msgs.push(MsgWriter::new(xid, ZXDG_OUTPUT_DESTROY).finish());
        }
        if o.version >= 3 {
            msgs.push(MsgWriter::new(o.id, WL_OUTPUT_RELEASE).finish());
        }
    }
    msgs
}

fn apply_output_event(outputs: &mut [OutputState], ev: &WireEvent) -> Result<(), String> {
    if let Some(o) = outputs.iter_mut().find(|o| o.id == ev.obj_id) {
        match ev.opcode {
            WL_OUTPUT_GEOMETRY_EVENT => {
                o.raw_pos = [ev.i32(0)?, ev.i32(4)?];
            }
            WL_OUTPUT_MODE_EVENT => {
                let flags = ev.u32(0)?;
                if flags & 1 != 0 {
                    o.mode_size = [ev.i32(4)?, ev.i32(8)?];
                }
            }
            _ => {}
        }
    } else if let Some(o) = outputs.iter_mut().find(|o| o.xdg_id == Some(ev.obj_id)) {
        match ev.opcode {
            ZXDG_OUTPUT_LOGICAL_POS_EVENT => {
                o.logical_pos = [ev.i32(0)?, ev.i32(4)?];
            }
            ZXDG_OUTPUT_LOGICAL_SIZE_EVENT => {
                o.logical_size = [ev.i32(0)?, ev.i32(4)?];
            }
            3 => {
                let (name, _) = ev.str(0)?;
                if !name.is_empty() {
                    o.name = name;
                }
            }
            _ => {}
        }
    }
    Ok(())
}

impl OutputState {
    fn bounds(&self) -> [f64; 4] {
        let [w, h] = if self.logical_size[0] > 0 && self.logical_size[1] > 0 {
            self.logical_size
        } else {
            self.mode_size
        };
        let [x, y] = if self.logical_size[0] > 0 && self.logical_size[1] > 0 {
            self.logical_pos
        } else {
            self.raw_pos
        };
        [x as f64, y as f64, w.max(1) as f64, h.max(1) as f64]
    }

    fn scale(&self) -> f64 {
        let b = self.bounds();
        if self.mode_size[0] > 0 && b[2] > 0.0 {
            self.mode_size[0] as f64 / b[2]
        } else {
            1.0
        }
    }
}

fn socket_path() -> Result<PathBuf, String> {
    let display = env::var("WAYLAND_DISPLAY").unwrap_or_else(|_| "wayland-0".into());
    if display.starts_with('/') {
        return Ok(PathBuf::from(display));
    }
    let runtime = env::var("XDG_RUNTIME_DIR").map_err(|_| "XDG_RUNTIME_DIR is not set")?;
    Ok(PathBuf::from(runtime).join(display))
}

struct WaylandConn {
    stream: UnixStream,
    next_id: u32,
    globals: Vec<Global>,
}

impl WaylandConn {
    fn connect() -> Result<Self, String> {
        let path = socket_path()?;
        let stream = UnixStream::connect(&path)
            .map_err(|e| format!("cannot connect to Wayland socket {}: {e}", path.display()))?;
        let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
        let _ = stream.set_write_timeout(Some(Duration::from_secs(5)));
        let mut conn = WaylandConn {
            stream,
            next_id: 2,
            globals: Vec::new(),
        };
        conn.discover_globals()?;
        Ok(conn)
    }

    fn alloc_id(&mut self) -> u32 {
        let id = self.next_id;
        self.next_id += 1;
        id
    }

    fn send(&mut self, msg: &[u8]) -> Result<(), String> {
        self.stream
            .write_all(msg)
            .map_err(|e| format!("wayland write failed: {e}"))
    }

    fn send_with_fd(&mut self, msg: &[u8], fd: RawFd) -> Result<(), String> {
        send_bytes_with_fd(&self.stream, msg, fd)
    }

    fn flush(&mut self) -> Result<(), String> {
        self.stream.flush().map_err(|e| format!("wayland flush failed: {e}"))
    }

    fn read_event(&mut self) -> Result<WireEvent, String> {
        loop {
            let mut hdr = [0u8; 8];
            self.stream
                .read_exact(&mut hdr)
                .map_err(|e| format!("wayland read header failed: {e}"))?;
            let obj_id = u32::from_ne_bytes(hdr[0..4].try_into().unwrap());
            let word1 = u32::from_ne_bytes(hdr[4..8].try_into().unwrap());
            let size = (word1 >> 16) as usize;
            let opcode = (word1 & 0xffff) as u16;
            if size < 8 {
                return Err(format!("invalid wayland message size {size}"));
            }
            let mut payload = vec![0u8; size - 8];
            if !payload.is_empty() {
                self.stream
                    .read_exact(&mut payload)
                    .map_err(|e| format!("wayland read payload failed: {e}"))?;
            }
            let ev = WireEvent {
                obj_id,
                opcode,
                payload,
            };
            if ev.obj_id == WL_DISPLAY_ID {
                if ev.opcode == WL_DISPLAY_ERROR_EVENT {
                    let target = ev.u32(0)?;
                    let code = ev.u32(4)?;
                    let (msg, _) = ev.str(8)?;
                    return Err(format!("wayland error on object {target} (code {code}): {msg}"));
                }
                if ev.opcode == WL_DISPLAY_DELETE_ID_EVENT {
                    continue;
                }
            }
            return Ok(ev);
        }
    }

    fn sync_with(&mut self, mut on_event: impl FnMut(&WireEvent) -> Result<(), String>) -> Result<(), String> {
        let cb = self.alloc_id();
        self.send(&MsgWriter::new(WL_DISPLAY_ID, WL_DISPLAY_SYNC).u32(cb).finish())?;
        self.flush()?;
        loop {
            let ev = self.read_event()?;
            if ev.obj_id == cb && ev.opcode == WL_CALLBACK_DONE_EVENT {
                return Ok(());
            }
            on_event(&ev)?;
        }
    }

    fn discover_globals(&mut self) -> Result<(), String> {
        let reg = self.alloc_id();
        self.send(&MsgWriter::new(WL_DISPLAY_ID, WL_DISPLAY_GET_REGISTRY).u32(reg).finish())?;
        let mut found = Vec::new();
        self.sync_with(|ev| {
            if ev.obj_id == reg && ev.opcode == WL_REGISTRY_GLOBAL_EVENT {
                let name = ev.u32(0)?;
                let (interface, off) = ev.str(4)?;
                let version = ev.u32(off)?;
                found.push(Global {
                    name,
                    interface,
                    version,
                });
            }
            Ok(())
        })?;
        self.globals = found;
        Ok(())
    }

    fn bind(&mut self, interface: &str, max_version: u32) -> Result<(u32, u32), String> {
        let g = self
            .globals
            .iter()
            .find(|g| g.interface == interface)
            .ok_or_else(|| format!("Wayland compositor does not advertise {interface}"))?
            .clone();
        let version = g.version.min(max_version);
        let id = self.alloc_id();
        self.send(
            &MsgWriter::new(2, WL_REGISTRY_BIND) // registry is always id 2
                .u32(g.name)
                .str(&g.interface)
                .u32(version)
                .u32(id)
                .finish(),
        )?;
        Ok((id, version))
    }

    fn destroy_outputs(&mut self, outputs: &[OutputState]) {
        for msg in destroy_output_messages(outputs) {
            let _ = self.send(&msg);
        }
        let _ = self.flush();
    }

    fn discover_outputs(&mut self, xdg_mgr: Option<u32>) -> Result<Vec<OutputState>, String> {
        let output_globals: Vec<Global> = self
            .globals
            .iter()
            .filter(|g| g.interface == "wl_output")
            .cloned()
            .collect();
        if output_globals.is_empty() {
            return Err("no wl_output reported by Wayland compositor".into());
        }

        let mut outputs = Vec::with_capacity(output_globals.len());

        for (idx, g) in output_globals.iter().enumerate() {
            let out_id = self.alloc_id();
            let ver = g.version.min(4);
            self.send(
                &MsgWriter::new(2, WL_REGISTRY_BIND)
                    .u32(g.name)
                    .str("wl_output")
                    .u32(ver)
                    .u32(out_id)
                    .finish(),
            )?;
            let xdg_id = xdg_mgr.map(|mgr| {
                let xid = self.alloc_id();
                (mgr, xid)
            });
            if let Some((mgr, xid)) = xdg_id {
                self.send(
                    &MsgWriter::new(mgr, ZXDG_OUTPUT_MGR_GET_XDG_OUTPUT)
                        .u32(xid)
                        .u32(out_id)
                        .finish(),
                )?;
            }
            outputs.push(OutputState {
                id: out_id,
                global_name: g.name,
                version: ver,
                xdg_id: xdg_id.map(|(_, x)| x),
                name: format!("output-{}", idx + 1),
                logical_pos: [0, 0],
                logical_size: [0, 0],
                raw_pos: [0, 0],
                mode_size: [0, 0],
            });
        }

        self.sync_with(|ev| apply_output_event(&mut outputs, ev))?;
        Ok(outputs)
    }

    /// Refreshes output geometry/mode in place with zero new object bindings.
    /// Only destroys and re-binds outputs when `wl_registry` reports a hotplug.
    fn refresh_outputs(&mut self, xdg_mgr: Option<u32>, outputs: &mut Vec<OutputState>) -> Result<(), String> {
        let mut globals = std::mem::take(&mut self.globals);
        let mut changed = false;
        let res = self.sync_with(|ev| {
            if ev.obj_id == 2 && ev.opcode == WL_REGISTRY_GLOBAL_EVENT {
                let name = ev.u32(0)?;
                let (interface, off) = ev.str(4)?;
                let version = ev.u32(off)?;
                if interface == "wl_output" && !globals.iter().any(|g| g.name == name) {
                    changed = true;
                }
                globals.retain(|g| g.name != name);
                globals.push(Global {
                    name,
                    interface,
                    version,
                });
            } else if ev.obj_id == 2 && ev.opcode == WL_REGISTRY_GLOBAL_REMOVE_EVENT {
                let name = ev.u32(0)?;
                if outputs.iter().any(|o| o.global_name == name) {
                    changed = true;
                }
                globals.retain(|g| g.name != name);
            } else {
                apply_output_event(outputs, ev)?;
            }
            Ok(())
        });
        self.globals = globals;
        res?;
        if changed {
            self.destroy_outputs(outputs);
            *outputs = self.discover_outputs(xdg_mgr)?;
        }
        Ok(())
    }
}

// ------------------------------------------------------------------ screencopy capture

/// Wayland `wl_shm` pixel format constant -> [`PixelFormat`].
pub fn shm_pixel_format(shm_format: u32) -> Option<PixelFormat> {
    match shm_format {
        0 | 1 => Some(PixelFormat::BGRX),                     // ARGB8888 / XRGB8888
        0x3432_4241 | 0x3432_4258 => Some(PixelFormat::RGBX), // ABGR8888 / XBGR8888
        0x3033_5258 => Some(PixelFormat {
            // XRGB2101010
            bits_per_pixel: 32,
            red_mask: 0x3ff0_0000,
            green_mask: 0x000f_fc00,
            blue_mask: 0x0000_03ff,
            lsb_first: true,
        }),
        0x3033_4258 | 0x3033_4241 => Some(PixelFormat {
            // XBGR2101010 / ABGR2101010
            bits_per_pixel: 32,
            red_mask: 0x0000_03ff,
            green_mask: 0x000f_fc00,
            blue_mask: 0x3ff0_0000,
            lsb_first: true,
        }),
        _ => None,
    }
}

/// Pure Wayland `zwlr_screencopy_manager_v1` screen capture backend.
pub struct WlrCapture {
    conn: WaylandConn,
    wl_shm: u32,
    screencopy_mgr: u32,
    screencopy_ver: u32,
    xdg_mgr: Option<u32>,
    outputs: Vec<OutputState>,
}

impl WlrCapture {
    pub fn connect() -> Result<Self, String> {
        let mut conn = WaylandConn::connect()?;
        let (wl_shm, _) = conn.bind("wl_shm", 1)?;
        let (screencopy_mgr, screencopy_ver) = conn.bind("zwlr_screencopy_manager_v1", 3)?;
        let xdg_mgr = conn.bind("zxdg_output_manager_v1", 3).ok().map(|(id, _)| id);
        let outputs = conn.discover_outputs(xdg_mgr)?;
        Ok(WlrCapture {
            conn,
            wl_shm,
            screencopy_mgr,
            screencopy_ver,
            xdg_mgr,
            outputs,
        })
    }
}

impl Drop for WlrCapture {
    fn drop(&mut self) {
        self.conn.destroy_outputs(&self.outputs);
    }
}

impl Capture for WlrCapture {
    fn displays(&self) -> Vec<DisplayInfo> {
        self.outputs
            .iter()
            .enumerate()
            .map(|(i, o)| {
                let b = o.bounds();
                DisplayInfo {
                    id: (i + 1) as u32,
                    width_pt: b[2],
                    height_pt: b[3],
                    scale: o.scale(),
                    origin: [b[0], b[1]],
                }
            })
            .collect()
    }

    fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
        self.outputs.get(display.checked_sub(1)? as usize).map(|o| o.bounds())
    }

    fn windows(&self) -> Vec<WindowInfo> {
        Vec::new()
    }

    fn refresh(&mut self) {
        let _ = self.conn.refresh_outputs(self.xdg_mgr, &mut self.outputs);
    }

    fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String> {
        if plan.keep.is_some() {
            return Err("Private mode is not supported with full-output Wayland screencopy".into());
        }
        let out = self
            .outputs
            .get(display.checked_sub(1).ok_or("unknown display")? as usize)
            .ok_or("unknown display")?
            .clone();
        let bounds = out.bounds();

        let frame_id = self.conn.alloc_id();
        self.conn.send(
            &MsgWriter::new(self.screencopy_mgr, ZWLR_SCREENCOPY_MGR_CAPTURE_OUTPUT)
                .u32(frame_id)
                .i32(1) // overlay_cursor = true
                .u32(out.id)
                .finish(),
        )?;
        self.conn.flush()?;

        let mut chosen: Option<(u32, u32, u32, u32, PixelFormat)> = None;
        let mut y_invert = false;
        loop {
            let ev = self.conn.read_event()?;
            if ev.obj_id != frame_id {
                continue;
            }
            match ev.opcode {
                ZWLR_SCREENCOPY_FRAME_BUFFER_EVENT => {
                    let fmt_raw = ev.u32(0)?;
                    let w = ev.u32(4)?;
                    let h = ev.u32(8)?;
                    let stride = ev.u32(12)?;
                    if chosen.is_none()
                        && let Some(pf) = shm_pixel_format(fmt_raw)
                    {
                        chosen = Some((fmt_raw, w, h, stride, pf));
                    }
                    if self.screencopy_ver < 3 {
                        break;
                    }
                }
                ZWLR_SCREENCOPY_FRAME_FLAGS_EVENT => {
                    let flags = ev.u32(0)?;
                    y_invert = (flags & SCREENCOPY_Y_INVERT) != 0;
                }
                ZWLR_SCREENCOPY_FRAME_BUFFER_DONE_EVENT => break,
                ZWLR_SCREENCOPY_FRAME_FAILED_EVENT => {
                    let _ = self
                        .conn
                        .send(&MsgWriter::new(frame_id, ZWLR_SCREENCOPY_FRAME_DESTROY).finish());
                    return Err("Wayland screencopy frame capture failed".into());
                }
                _ => {}
            }
        }

        let Some((fmt_raw, width, height, stride, pf)) = chosen else {
            let _ = self
                .conn
                .send(&MsgWriter::new(frame_id, ZWLR_SCREENCOPY_FRAME_DESTROY).finish());
            return Err("Wayland screencopy offered no supported wl_shm pixel format".into());
        };
        let byte_len = stride as usize * height as usize;
        let mut file = create_shm_file(byte_len)?;

        let pool_id = self.conn.alloc_id();
        self.conn.send_with_fd(
            &MsgWriter::new(self.wl_shm, WL_SHM_CREATE_POOL)
                .u32(pool_id)
                .i32(byte_len as i32)
                .finish(),
            file.as_raw_fd(),
        )?;
        let buf_id = self.conn.alloc_id();
        self.conn.send(
            &MsgWriter::new(pool_id, WL_SHM_POOL_CREATE_BUFFER)
                .u32(buf_id)
                .i32(0)
                .i32(width as i32)
                .i32(height as i32)
                .i32(stride as i32)
                .u32(fmt_raw)
                .finish(),
        )?;
        self.conn.send(
            &MsgWriter::new(frame_id, ZWLR_SCREENCOPY_FRAME_COPY)
                .u32(buf_id)
                .finish(),
        )?;
        self.conn.flush()?;

        let copy_result: Result<(), String> = loop {
            let ev = self.conn.read_event()?;
            if ev.obj_id != frame_id {
                continue;
            }
            match ev.opcode {
                ZWLR_SCREENCOPY_FRAME_FLAGS_EVENT => {
                    let flags = ev.u32(0)?;
                    y_invert = (flags & SCREENCOPY_Y_INVERT) != 0;
                }
                ZWLR_SCREENCOPY_FRAME_READY_EVENT => break Ok(()),
                ZWLR_SCREENCOPY_FRAME_FAILED_EVENT => {
                    break Err("Wayland screencopy copy failed".into());
                }
                _ => {}
            }
        };

        let _ = self
            .conn
            .send(&MsgWriter::new(frame_id, ZWLR_SCREENCOPY_FRAME_DESTROY).finish());
        let _ = self.conn.send(&MsgWriter::new(buf_id, WL_BUFFER_DESTROY).finish());
        let _ = self.conn.send(&MsgWriter::new(pool_id, WL_SHM_POOL_DESTROY).finish());
        let _ = self.conn.flush();
        copy_result?;

        let mut raw = vec![0u8; byte_len];
        file.seek(SeekFrom::Start(0))
            .map_err(|e| format!("screencopy seek failed: {e}"))?;
        file.read_exact(&mut raw)
            .map_err(|e| format!("screencopy read failed: {e}"))?;

        if y_invert {
            let row_bytes = stride as usize;
            let mut flipped = vec![0u8; byte_len];
            for y in 0..height as usize {
                let src = &raw[(height as usize - 1 - y) * row_bytes..(height as usize - y) * row_bytes];
                flipped[y * row_bytes..(y + 1) * row_bytes].copy_from_slice(src);
            }
            raw = flipped;
        }

        let rgb = pixels::to_rgb(&raw, width, height, stride as usize, pf)?;
        let full = Canvas { width, height, rgb };
        let region = [
            plan.region[0] - bounds[0],
            plan.region[1] - bounds[1],
            plan.region[2],
            plan.region[3],
        ];
        let r = pixels::to_canvas(region, [0.0, 0.0, bounds[2], bounds[3]], [width, height]);
        let mut canvas = Canvas::black(r[2].max(1) as u32, r[3].max(1) as u32);
        canvas.paste(&full.rgb, full.width, full.height, -r[0], -r[1], [0, 0, r[2], r[3]]);
        let canvas = canvas.fit_width(pixels::frame_width());
        Ok(Frame {
            jpeg: canvas.jpeg(pixels::JPEG_QUALITY)?,
            width: canvas.width,
            height: canvas.height,
            owner: None,
        })
    }
}

// ------------------------------------------------------------------ virtual input

struct EvdevKey {
    code: u32,
    shift: bool,
    mod_bit: u32,
}

const KEY_TABLE: &[(u32, u32, &str, Option<&str>)] = &[
    // (unshifted_keysym, evdev_code, xkb_unshifted, xkb_shifted)
    (0xff1b, 1, "Escape", None),
    (b'1' as u32, 2, "1", Some("exclam")),
    (b'2' as u32, 3, "2", Some("at")),
    (b'3' as u32, 4, "3", Some("numbersign")),
    (b'4' as u32, 5, "4", Some("dollar")),
    (b'5' as u32, 6, "5", Some("percent")),
    (b'6' as u32, 7, "6", Some("asciicircum")),
    (b'7' as u32, 8, "7", Some("ampersand")),
    (b'8' as u32, 9, "8", Some("asterisk")),
    (b'9' as u32, 10, "9", Some("parenleft")),
    (b'0' as u32, 11, "0", Some("parenright")),
    (b'-' as u32, 12, "minus", Some("underscore")),
    (b'=' as u32, 13, "equal", Some("plus")),
    (0xff08, 14, "BackSpace", None),
    (0xff09, 15, "Tab", None),
    (b'q' as u32, 16, "q", Some("Q")),
    (b'w' as u32, 17, "w", Some("W")),
    (b'e' as u32, 18, "e", Some("E")),
    (b'r' as u32, 19, "r", Some("R")),
    (b't' as u32, 20, "t", Some("T")),
    (b'y' as u32, 21, "y", Some("Y")),
    (b'u' as u32, 22, "u", Some("U")),
    (b'i' as u32, 23, "i", Some("I")),
    (b'o' as u32, 24, "o", Some("O")),
    (b'p' as u32, 25, "p", Some("P")),
    (b'[' as u32, 26, "bracketleft", Some("braceleft")),
    (b']' as u32, 27, "bracketright", Some("braceright")),
    (0xff0d, 28, "Return", None),
    (0xffe3, 29, "Control_L", None),
    (b'a' as u32, 30, "a", Some("A")),
    (b's' as u32, 31, "s", Some("S")),
    (b'd' as u32, 32, "d", Some("D")),
    (b'f' as u32, 33, "f", Some("F")),
    (b'g' as u32, 34, "g", Some("G")),
    (b'h' as u32, 35, "h", Some("H")),
    (b'j' as u32, 36, "j", Some("J")),
    (b'k' as u32, 37, "k", Some("K")),
    (b'l' as u32, 38, "l", Some("L")),
    (b';' as u32, 39, "semicolon", Some("colon")),
    (b'\'' as u32, 40, "apostrophe", Some("quotedbl")),
    (b'`' as u32, 41, "grave", Some("asciitilde")),
    (0xffe1, 42, "Shift_L", None),
    (b'\\' as u32, 43, "backslash", Some("bar")),
    (b'z' as u32, 44, "z", Some("Z")),
    (b'x' as u32, 45, "x", Some("X")),
    (b'c' as u32, 46, "c", Some("C")),
    (b'v' as u32, 47, "v", Some("V")),
    (b'b' as u32, 48, "b", Some("B")),
    (b'n' as u32, 49, "n", Some("N")),
    (b'm' as u32, 50, "m", Some("M")),
    (b',' as u32, 51, "comma", Some("less")),
    (b'.' as u32, 52, "period", Some("greater")),
    (b'/' as u32, 53, "slash", Some("question")),
    (0xffe2, 54, "Shift_R", None),
    (0xffe9, 56, "Alt_L", None),
    (b' ' as u32, 57, "space", None),
    (0xffe5, 58, "Caps_Lock", None),
    (0xffbe, 59, "F1", None),
    (0xffbf, 60, "F2", None),
    (0xffc0, 61, "F3", None),
    (0xffc1, 62, "F4", None),
    (0xffc2, 63, "F5", None),
    (0xffc3, 64, "F6", None),
    (0xffc4, 65, "F7", None),
    (0xffc5, 66, "F8", None),
    (0xffc6, 67, "F9", None),
    (0xffc7, 68, "F10", None),
    (0xffc8, 87, "F11", None),
    (0xffc9, 88, "F12", None),
    (0xffe4, 97, "Control_R", None),
    (0xffea, 100, "Alt_R", None),
    (0xff50, 102, "Home", None),
    (0xff52, 103, "Up", None),
    (0xff55, 104, "Prior", None),
    (0xff51, 105, "Left", None),
    (0xff53, 106, "Right", None),
    (0xff57, 107, "End", None),
    (0xff54, 108, "Down", None),
    (0xff56, 109, "Next", None),
    (0xff63, 110, "Insert", None),
    (0xffff, 111, "Delete", None),
    (0x1008_ff12, 113, "XF86AudioMute", None),
    (0x1008_ff11, 114, "XF86AudioLowerVolume", None),
    (0x1008_ff13, 115, "XF86AudioRaiseVolume", None),
    (0xffeb, 125, "Super_L", None),
    (0xffec, 126, "Super_R", None),
    (0xff6a, 138, "Help", None),
];

const SHIFTED_CHARS: &[(u32, u32)] = &[
    (b'!' as u32, 2),
    (b'@' as u32, 3),
    (b'#' as u32, 4),
    (b'$' as u32, 5),
    (b'%' as u32, 6),
    (b'^' as u32, 7),
    (b'&' as u32, 8),
    (b'*' as u32, 9),
    (b'(' as u32, 10),
    (b')' as u32, 11),
    (b'_' as u32, 12),
    (b'+' as u32, 13),
    (b'{' as u32, 26),
    (b'}' as u32, 27),
    (b':' as u32, 39),
    (b'"' as u32, 40),
    (b'~' as u32, 41),
    (b'|' as u32, 43),
    (b'<' as u32, 51),
    (b'>' as u32, 52),
    (b'?' as u32, 53),
];

fn mod_bit_for(keysym: u32) -> u32 {
    match keysym {
        0xffe1 | 0xffe2 => MOD_SHIFT,
        0xffe5 => MOD_LOCK,
        0xffe3 | 0xffe4 => MOD_CTRL,
        0xffe9 | 0xffea => MOD_ALT,
        0xffeb | 0xffec => MOD_SUPER,
        _ => 0,
    }
}

fn lookup_evdev(keysym: u32) -> Option<EvdevKey> {
    if let Some(&(_, code, _, _)) = KEY_TABLE.iter().find(|&&(sym, _, _, _)| sym == keysym) {
        return Some(EvdevKey {
            code,
            shift: false,
            mod_bit: mod_bit_for(keysym),
        });
    }
    if (b'A' as u32..=b'Z' as u32).contains(&keysym) {
        let lower = keysym + 32;
        if let Some(&(_, code, _, _)) = KEY_TABLE.iter().find(|&&(sym, _, _, _)| sym == lower) {
            return Some(EvdevKey {
                code,
                shift: true,
                mod_bit: 0,
            });
        }
    }
    if let Some(&(_, code)) = SHIFTED_CHARS.iter().find(|&&(sym, _)| sym == keysym) {
        return Some(EvdevKey {
            code,
            shift: true,
            mod_bit: 0,
        });
    }
    None
}

fn build_xkb_keymap(extra_keysym: Option<u32>) -> String {
    let mut out = String::from(
        "xkb_keymap {\n\
         xkb_keycodes \"freefall\" {\n\
         minimum = 8;\n\
         maximum = 255;\n",
    );
    for &(_, code, _, _) in KEY_TABLE {
        out.push_str(&format!("<K{code}> = {};\n", code + 8));
    }
    out.push_str(&format!("<K{KEY_EXTRA_UNICODE}> = {};\n", KEY_EXTRA_UNICODE + 8));
    out.push_str(
        "};\n\
         xkb_types \"freefall\" {\n\
         virtual_modifiers NumLock;\n\
         type \"ONE_LEVEL\" { modifiers = none; map[none] = Level1; level_name[Level1] = \"Any\"; };\n\
         type \"TWO_LEVEL\" { modifiers = Shift; map[Shift] = Level2; level_name[Level1] = \"Base\"; level_name[Level2] = \"Shift\"; };\n\
         };\n\
         xkb_compatibility \"freefall\" {\n\
         interpret Any+AnyOf(all) { action = SetMods(modifiers=modMapMods); };\n\
         };\n\
         xkb_symbols \"freefall\" {\n",
    );
    for &(_, code, base, shifted) in KEY_TABLE {
        if let Some(sh) = shifted {
            out.push_str(&format!("key <K{code}> {{ [ {base}, {sh} ] }};\n"));
        } else {
            out.push_str(&format!("key <K{code}> {{ [ {base} ] }};\n"));
        }
    }
    if let Some(sym) = extra_keysym {
        let cp = if sym >= 0x0100_0000 { sym - 0x0100_0000 } else { sym };
        out.push_str(&format!("key <K{KEY_EXTRA_UNICODE}> {{ [ U{cp:04X} ] }};\n"));
    }
    out.push_str(
        "modifier_map Shift { <K42>, <K54> };\n\
         modifier_map Lock { <K58> };\n\
         modifier_map Control { <K29>, <K97> };\n\
         modifier_map Mod1 { <K56>, <K100> };\n\
         modifier_map Mod4 { <K125>, <K126> };\n\
         };\n\
         };\n",
    );
    out
}

/// Computes the global bounding box `[min_x, min_y, width, height]` covering all outputs.
pub fn desktop_bounds(rects: &[[f64; 4]]) -> [f64; 4] {
    let min_x = rects.iter().map(|r| r[0]).fold(f64::INFINITY, f64::min);
    let min_y = rects.iter().map(|r| r[1]).fold(f64::INFINITY, f64::min);
    let max_x = rects.iter().map(|r| r[0] + r[2]).fold(f64::NEG_INFINITY, f64::max);
    let max_y = rects.iter().map(|r| r[1] + r[3]).fold(f64::NEG_INFINITY, f64::max);
    if !min_x.is_finite() {
        return [0.0, 0.0, 1.0, 1.0];
    }
    [min_x, min_y, (max_x - min_x).max(1.0), (max_y - min_y).max(1.0)]
}

/// Maps a global logical coordinate `(x, y)` into `zwlr_virtual_pointer_v1::motion_absolute` units.
pub fn motion_abs_coords(desktop: [f64; 4], x: f64, y: f64) -> (u32, u32, u32, u32) {
    let lx = ((x - desktop[0]).clamp(0.0, desktop[2]) * 100.0).round() as u32;
    let ly = ((y - desktop[1]).clamp(0.0, desktop[3]) * 100.0).round() as u32;
    let x_ext = (desktop[2] * 100.0).round().max(1.0) as u32;
    let y_ext = (desktop[3] * 100.0).round().max(1.0) as u32;
    (lx, ly, x_ext, y_ext)
}

/// Selects the output index and bounds `[x, y, w, h]` containing `(px, py)`,
/// or the nearest output if `(px, py)` falls outside all output rectangles.
pub fn output_rect_for_point(rects: &[[f64; 4]], px: f64, py: f64) -> Option<(usize, [f64; 4])> {
    if let Some((idx, r)) = rects
        .iter()
        .enumerate()
        .find(|(_, r)| px >= r[0] && px <= r[0] + r[2] && py >= r[1] && py <= r[1] + r[3])
    {
        return Some((idx, *r));
    }
    rects
        .iter()
        .enumerate()
        .min_by(|(_, a), (_, b)| {
            let dist = |r: &[f64; 4]| {
                let cx = px.clamp(r[0], r[0] + r[2]);
                let cy = py.clamp(r[1], r[1] + r[3]);
                (px - cx).powi(2) + (py - cy).powi(2)
            };
            dist(a).total_cmp(&dist(b))
        })
        .map(|(i, r)| (i, *r))
}

/// Wayland drive-mode input backend (`zwlr_virtual_pointer_v1` + `zwp_virtual_keyboard_v1`).
pub struct WlrInput {
    conn: WaylandConn,
    seat: u32,
    vp_mgr: u32,
    vp_ver: u32,
    vpointer: u32,
    active_vpointer: u32,
    output_vpointers: Vec<Option<u32>>,
    vkeyboard: u32,
    xdg_mgr: Option<u32>,
    outputs: Vec<OutputState>,
    desktop: [f64; 4],
    started: Instant,
    held: Held,
    mod_mask: u32,
    extra_keysym: Option<u32>,
}

impl Drop for WlrInput {
    fn drop(&mut self) {
        self.conn.destroy_outputs(&self.outputs);
    }
}

impl WlrInput {
    pub fn connect() -> Result<Self, String> {
        let mut conn = WaylandConn::connect()?;
        let (seat, _) = conn.bind("wl_seat", 5)?;
        let (vp_mgr, vp_ver) = conn.bind("zwlr_virtual_pointer_manager_v1", 2)?;
        let (vk_mgr, _) = conn.bind("zwp_virtual_keyboard_manager_v1", 1)?;
        let xdg_mgr = conn.bind("zxdg_output_manager_v1", 3).ok().map(|(id, _)| id);
        let outputs = conn.discover_outputs(xdg_mgr)?;
        let rects: Vec<[f64; 4]> = outputs.iter().map(|o| o.bounds()).collect();
        let desktop = desktop_bounds(&rects);

        let vpointer = conn.alloc_id();
        conn.send(
            &MsgWriter::new(vp_mgr, ZWLR_VPOINTER_MGR_CREATE)
                .u32(seat)
                .u32(vpointer)
                .finish(),
        )?;

        let vkeyboard = conn.alloc_id();
        conn.send(
            &MsgWriter::new(vk_mgr, ZWP_VKBD_MGR_CREATE)
                .u32(seat)
                .u32(vkeyboard)
                .finish(),
        )?;

        let output_vpointers = vec![None; outputs.len()];
        let mut input = WlrInput {
            conn,
            seat,
            vp_mgr,
            vp_ver,
            vpointer,
            active_vpointer: vpointer,
            output_vpointers,
            vkeyboard,
            xdg_mgr,
            outputs,
            desktop,
            started: Instant::now(),
            held: Held::default(),
            mod_mask: 0,
            extra_keysym: None,
        };
        input.upload_keymap(None)?;
        Ok(input)
    }

    fn ms(&self) -> u32 {
        self.started.elapsed().as_millis() as u32
    }

    fn upload_keymap(&mut self, extra: Option<u32>) -> Result<(), String> {
        let keymap = build_xkb_keymap(extra);
        let bytes = keymap.as_bytes();
        let mut file = create_shm_file(bytes.len() + 1)?;
        file.write_all(bytes)
            .and_then(|_| file.write_all(&[0]))
            .map_err(|e| format!("failed to write XKB keymap: {e}"))?;
        let size = (bytes.len() + 1) as u32;
        self.conn.send_with_fd(
            &MsgWriter::new(self.vkeyboard, ZWP_VKBD_KEYMAP)
                .u32(XKB_KEYMAP_FORMAT_TEXT_V1)
                .u32(size)
                .finish(),
            file.as_raw_fd(),
        )?;
        self.conn.sync_with(|_| Ok(()))?;
        self.extra_keysym = extra;
        Ok(())
    }

    fn send_modifiers(&mut self, mods: u32) -> Result<(), String> {
        self.conn.send(
            &MsgWriter::new(self.vkeyboard, ZWP_VKBD_MODIFIERS)
                .u32(mods)
                .u32(0)
                .u32(0)
                .u32(0)
                .finish(),
        )
    }

    fn emit_key(&mut self, keysym: u32, press: bool) -> Result<(), String> {
        let t = self.ms();
        if let Some(ev) = lookup_evdev(keysym) {
            if ev.shift && press && (self.mod_mask & MOD_SHIFT) == 0 {
                self.conn.send(
                    &MsgWriter::new(self.vkeyboard, ZWP_VKBD_KEY)
                        .u32(t)
                        .u32(KEY_LEFTSHIFT)
                        .u32(1)
                        .finish(),
                )?;
                self.send_modifiers(self.mod_mask | MOD_SHIFT)?;
            }
            if ev.mod_bit != 0 {
                if press {
                    self.mod_mask |= ev.mod_bit;
                } else {
                    self.mod_mask &= !ev.mod_bit;
                }
            }
            self.conn.send(
                &MsgWriter::new(self.vkeyboard, ZWP_VKBD_KEY)
                    .u32(t)
                    .u32(ev.code)
                    .u32(press as u32)
                    .finish(),
            )?;
            let effective = if ev.shift && press {
                self.mod_mask | MOD_SHIFT
            } else {
                self.mod_mask
            };
            self.send_modifiers(effective)?;
            if ev.shift && !press && (self.mod_mask & MOD_SHIFT) == 0 {
                self.conn.send(
                    &MsgWriter::new(self.vkeyboard, ZWP_VKBD_KEY)
                        .u32(t)
                        .u32(KEY_LEFTSHIFT)
                        .u32(0)
                        .finish(),
                )?;
                self.send_modifiers(self.mod_mask)?;
            }
            return self.conn.flush();
        }
        if press && self.extra_keysym != Some(keysym) {
            self.upload_keymap(Some(keysym))?;
        }
        self.conn.send(
            &MsgWriter::new(self.vkeyboard, ZWP_VKBD_KEY)
                .u32(t)
                .u32(KEY_EXTRA_UNICODE)
                .u32(press as u32)
                .finish(),
        )?;
        self.conn.flush()
    }

    fn pointer_for_output(&mut self, idx: usize) -> Result<u32, String> {
        if let Some(Some(vp)) = self.output_vpointers.get(idx) {
            return Ok(*vp);
        }
        let out_id = self.outputs.get(idx).ok_or("unknown output")?.id;
        let vp = self.conn.alloc_id();
        self.conn.send(
            &MsgWriter::new(self.vp_mgr, ZWLR_VPOINTER_MGR_CREATE_WITH_OUTPUT)
                .u32(self.seat)
                .u32(out_id)
                .u32(vp)
                .finish(),
        )?;
        if idx >= self.output_vpointers.len() {
            self.output_vpointers.resize(self.outputs.len(), None);
        }
        self.output_vpointers[idx] = Some(vp);
        Ok(vp)
    }

    fn emit_op(&mut self, op: &Op) -> Result<(), String> {
        let t = self.ms();
        match op {
            Op::Motion { x, y } => {
                let rects: Vec<[f64; 4]> = self.outputs.iter().map(|o| o.bounds()).collect();
                let (vp, (lx, ly, x_ext, y_ext)) = if self.vp_ver >= 2
                    && let Some((idx, rect)) = output_rect_for_point(&rects, *x, *y)
                {
                    (self.pointer_for_output(idx)?, motion_abs_coords(rect, *x, *y))
                } else {
                    (self.vpointer, motion_abs_coords(self.desktop, *x, *y))
                };
                self.active_vpointer = vp;
                self.conn.send(
                    &MsgWriter::new(vp, ZWLR_VPOINTER_MOTION_ABS)
                        .u32(t)
                        .u32(lx)
                        .u32(ly)
                        .u32(x_ext)
                        .u32(y_ext)
                        .finish(),
                )?;
                self.conn.send(&MsgWriter::new(vp, ZWLR_VPOINTER_FRAME).finish())?;
                self.conn.flush()
            }
            Op::Button { button, press } => {
                let vp = self.active_vpointer;
                self.conn.send(
                    &MsgWriter::new(vp, ZWLR_VPOINTER_BUTTON)
                        .u32(t)
                        .u32(keysyms::evdev_button(*button) as u32)
                        .u32(*press as u32)
                        .finish(),
                )?;
                self.conn.send(&MsgWriter::new(vp, ZWLR_VPOINTER_FRAME).finish())?;
                self.conn.flush()
            }
            Op::Scroll { x_button, count } => {
                let vp = self.active_vpointer;
                let axis: u32 = if *x_button >= 6 { 1 } else { 0 };
                let steps = if *x_button == 4 || *x_button == 6 {
                    -(*count as i32)
                } else {
                    *count as i32
                };
                self.conn.send(
                    &MsgWriter::new(vp, ZWLR_VPOINTER_AXIS_SOURCE)
                        .u32(0) // wheel
                        .finish(),
                )?;
                self.conn.send(
                    &MsgWriter::new(vp, ZWLR_VPOINTER_AXIS_DISCRETE)
                        .u32(t)
                        .u32(axis)
                        .fixed(steps as f64 * 15.0)
                        .i32(steps)
                        .finish(),
                )?;
                self.conn.send(
                    &MsgWriter::new(vp, ZWLR_VPOINTER_AXIS)
                        .u32(t)
                        .u32(axis)
                        .fixed(steps as f64 * 15.0)
                        .finish(),
                )?;
                self.conn.send(&MsgWriter::new(vp, ZWLR_VPOINTER_FRAME).finish())?;
                self.conn.flush()
            }
            Op::Key { keysym, press } => self.emit_key(*keysym, *press),
            Op::Sleep { ms } => {
                std::thread::sleep(Duration::from_millis(*ms));
                Ok(())
            }
        }
    }

    fn emit_event(&mut self, event: &PlannedEvent) -> Result<(), String> {
        for op in input::ops(std::slice::from_ref(event))? {
            self.emit_op(&op)?;
        }
        Ok(())
    }
}

impl Input for WlrInput {
    fn name(&self) -> &'static str {
        "wlr-virtual-input"
    }

    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        if mode != Mode::Drive {
            return input::ElementsOnly.post(events, mode, target);
        }
        if self.conn.refresh_outputs(self.xdg_mgr, &mut self.outputs).is_ok() {
            let rects: Vec<[f64; 4]> = self.outputs.iter().map(|o| o.bounds()).collect();
            self.desktop = desktop_bounds(&rects);
            if self.output_vpointers.len() != self.outputs.len() {
                self.output_vpointers = vec![None; self.outputs.len()];
                self.active_vpointer = self.vpointer;
            }
        }
        let mut held = std::mem::take(&mut self.held);
        let res = input::drive_post(&mut held, events, |ev| self.emit_event(ev));
        self.held = held;
        let _ = self.conn.sync_with(|_| Ok(()));
        res
    }

    fn held(&self) -> Vec<String> {
        self.held.names()
    }

    fn release_all(&mut self) -> Result<Vec<String>, String> {
        let mut held = std::mem::take(&mut self.held);
        let res = input::release_with(&mut held, freefall_client_core::plan::Held::release_events, |ev| {
            self.emit_event(ev)
        });
        self.held = held;
        let _ = self.conn.sync_with(|_| Ok(()));
        res
    }

    fn let_go(&mut self) -> Result<Vec<String>, String> {
        let mut held = std::mem::take(&mut self.held);
        let res = input::release_with(&mut held, freefall_client_core::plan::Held::let_go_events, |ev| {
            self.emit_event(ev)
        });
        self.held = held;
        let _ = self.conn.sync_with(|_| Ok(()));
        res
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wire_codec_packs_headers_and_padded_strings() {
        let bytes = MsgWriter::new(2, 0).u32(7).str("wl_shm").u32(1).u32(3).finish();
        assert_eq!(bytes.len() % 4, 0);
        let obj = u32::from_ne_bytes(bytes[0..4].try_into().unwrap());
        let word1 = u32::from_ne_bytes(bytes[4..8].try_into().unwrap());
        assert_eq!(obj, 2);
        assert_eq!(word1 >> 16, bytes.len() as u32);
        assert_eq!(word1 & 0xffff, 0);
        let ev = WireEvent {
            obj_id: 2,
            opcode: 0,
            payload: bytes[8..].to_vec(),
        };
        assert_eq!(ev.u32(0).unwrap(), 7);
        let (iface, next) = ev.str(4).unwrap();
        assert_eq!(iface, "wl_shm");
        assert_eq!(ev.u32(next).unwrap(), 1);
        assert_eq!(ev.u32(next + 4).unwrap(), 3);
    }

    #[test]
    fn keymap_and_lookup_cover_ascii_and_modifiers() {
        let map = build_xkb_keymap(Some(0xe9));
        assert!(map.contains("xkb_keymap"));
        assert!(map.contains("<K30> = 38;"));
        assert!(map.contains("U00E9"));

        let a = lookup_evdev(b'a' as u32).unwrap();
        assert_eq!((a.code, a.shift), (30, false));
        let cap_a = lookup_evdev(b'A' as u32).unwrap();
        assert_eq!((cap_a.code, cap_a.shift), (30, true));
        let at = lookup_evdev(b'@' as u32).unwrap();
        assert_eq!((at.code, at.shift), (3, true));
        let ctrl = lookup_evdev(0xffe3).unwrap();
        assert_eq!((ctrl.code, ctrl.mod_bit), (29, MOD_CTRL));
        assert!(lookup_evdev(0xe9).is_none());
    }

    #[test]
    fn shm_formats_and_desktop_bounds_handle_multi_monitor() {
        assert_eq!(shm_pixel_format(1), Some(PixelFormat::BGRX));
        assert_eq!(shm_pixel_format(0x3432_4258), Some(PixelFormat::RGBX));
        assert!(shm_pixel_format(0x3033_5258).is_some());
        assert!(shm_pixel_format(999999).is_none());

        let bounds = desktop_bounds(&[[0.0, 0.0, 1920.0, 1080.0], [1920.0, 0.0, 1440.0, 900.0]]);
        assert_eq!(bounds, [0.0, 0.0, 3360.0, 1080.0]);

        // Non-origin fractional-scaled dual-monitor layout (HDMI-A-1 1.25x + HDMI-A-2 1.0x)
        let dual = desktop_bounds(&[[1226.0, 76.0, 1536.0, 864.0], [2762.0, 140.0, 1280.0, 800.0]]);
        assert_eq!(dual, [1226.0, 76.0, 2816.0, 864.0]);
        assert_eq!(motion_abs_coords(dual, 1226.0, 76.0), (0, 0, 281_600, 86_400));
        assert_eq!(
            motion_abs_coords(dual, 4042.0, 940.0),
            (281_600, 86_400, 281_600, 86_400)
        );

        let rects = [[1226.0, 76.0, 1536.0, 864.0], [2762.0, 140.0, 1280.0, 800.0]];
        assert_eq!(output_rect_for_point(&rects, 1994.0, 508.0), Some((0, rects[0])));
        assert_eq!(output_rect_for_point(&rects, 3402.0, 540.0), Some((1, rects[1])));
        assert_eq!(output_rect_for_point(&rects, 100.0, 100.0), Some((0, rects[0])));
    }

    #[test]
    fn destroy_output_messages_respect_version_and_xdg_output() {
        let outputs = vec![
            OutputState {
                id: 10,
                global_name: 1,
                version: 4,
                xdg_id: Some(11),
                name: "HDMI-A-1".into(),
                logical_pos: [1226, 76],
                logical_size: [1536, 864],
                raw_pos: [0, 0],
                mode_size: [1920, 1080],
            },
            OutputState {
                id: 12,
                global_name: 2,
                version: 2,
                xdg_id: None,
                name: "HDMI-A-2".into(),
                logical_pos: [0, 0],
                logical_size: [0, 0],
                raw_pos: [2762, 140],
                mode_size: [1280, 800],
            },
        ];
        let msgs = destroy_output_messages(&outputs);
        assert_eq!(msgs.len(), 2, "xdg destroy (11) + wl_output release (10); skip v2 (12)");
        assert_eq!(u32::from_ne_bytes(msgs[0][0..4].try_into().unwrap()), 11);
        assert_eq!(u32::from_ne_bytes(msgs[1][0..4].try_into().unwrap()), 10);

        let mut mutable = outputs;
        let ev = WireEvent {
            obj_id: 11,
            opcode: ZXDG_OUTPUT_LOGICAL_SIZE_EVENT,
            payload: [1600i32.to_ne_bytes(), 900i32.to_ne_bytes()].concat(),
        };
        apply_output_event(&mut mutable, &ev).unwrap();
        assert_eq!(mutable[0].logical_size, [1600, 900]);
    }
}
