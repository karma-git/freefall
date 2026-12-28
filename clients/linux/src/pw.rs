//! Frames of a portal ScreenCast stream from PipeWire (Linux, `pipewire`
//! feature). The PipeWire loop runs on its own thread and keeps the newest
//! frame in a [`FrameSlot`]; capture takes a copy when it needs one.
//!
//! Two formats are offered, both 32-bit RGB: first the plain one, which
//! compositors answer with shared-memory buffers, then the same with the
//! linear DMA-BUF modifier, for compositors such as niri that only share
//! DMA-BUFs and require a modifier (public #1495). A linear DMA-BUF is mapped
//! read-only and copied. Only when neither offer finds a common format (a
//! compositor that shares tiled DMA-BUFs only) does the stream
//! reconnect once offering the tiled modifiers the GPU imports; those
//! buffers, and any DMA-BUF under a format that names no modifier, are read
//! back through EGL and GL ([`crate::gpu`]), never as rows by the CPU. If
//! that finds no format either, the stream's error stops capture at once.
//!
//! Once a format is negotiated, `SPA_PARAM_Buffers` explicitly advertises
//! `MemFd | MemPtr` (and `DmaBuf` under the linear format) so compositors and
//! WirePlumber activate the link with buffers the CPU can read.
//!
//! PipeWire is connected without `MAP_BUFFERS`: wlroots-based portals can send
//! `MemFd` buffers without `SPA_DATA_FLAG_READABLE`, which causes PipeWire's
//! automatic mapping to fault on read. [`copy_from_fd`] reads each `MemFd`
//! chunk via `pread` after validating the file bounds, avoiding both read-flag
//! faults and `SIGBUS` on truncation.
//!
//! Building this feature requires libpipewire-0.3 and clang.

use std::cell::{Cell, RefCell};
use std::os::fd::{BorrowedFd, RawFd};
use std::os::unix::fs::FileExt;
use std::rc::Rc;
use std::sync::Arc;
use std::time::Duration;

use pipewire as pw;
use pw::properties::properties;
use pw::spa;
use pw::spa::param::video::VideoFormat;
use pw::spa::pod::Pod;
use pw::stream::StreamState;

use crate::frames::{
    DmaBufPlane, DmaBufRoute, FrameSlot, GpuReadback, RawFrame, Skip, dmabuf_route, gpu_frame, single_plane,
};
use crate::pixels::{self, PixelFormat};
use crate::portal::{Link, RemoteNode, Stream, link_target, stream_failed};
use crate::portal_dbus::FrameSource;

// Some compositors offer one fixed frame rate instead of a range (COSMIC
// offers 60/1), so the range asked for must reach past it, or negotiation
// fails with "no more output formats" and no frame ever arrives. 5/1 stays
// the preferred rate where the compositor offers a range.
const MAX_FRAMERATE: u32 = 360;

// Spelled out: the `pw::keys` constants for these sit behind newer
// pipewire-rs version features than this crate enables.
const OBJECT_SERIAL: &str = "object.serial";
const TARGET_OBJECT: &str = "target.object";
/// WirePlumber links a stream whose target is missing to the default
/// source (a camera, for video) unless told not to.
const DONT_FALLBACK: &str = "node.dont-fallback";
const DONT_RECONNECT: &str = "node.dont-reconnect";
/// `DRM_FORMAT_MOD_LINEAR`: rows of pixels, the only DMA-BUF layout read here.
const MOD_LINEAR: i64 = 0;
/// `SPA_VIDEO_FLAG_MODIFIER`: the negotiated format carries a modifier.
/// Spelled out: libspa's constant sits behind a version feature.
const VIDEO_FLAG_MODIFIER: u32 = 1 << 2;
/// `SPA_POD_PROP_FLAG_DONT_FIXATE`: the choice is left for the other side
/// (the compositor) to fixate. Spelled out: libspa-rs has it behind a
/// version feature.
const PROP_DONT_FIXATE: u32 = 1 << 4;

pub struct PipeWireFrames {
    slot: Arc<FrameSlot>,
    stop: pw::channel::Sender<()>,
}

impl FrameSource for PipeWireFrames {
    fn latest_size(&self) -> Result<Option<[u32; 2]>, String> {
        self.slot.latest_size()
    }

    fn wait_frame(&self, timeout: Duration) -> Result<RawFrame, String> {
        self.slot.wait_frame(timeout)
    }
}

impl Drop for PipeWireFrames {
    fn drop(&mut self) {
        let _ = self.stop.send(());
    }
}

fn layout(f: VideoFormat) -> Option<PixelFormat> {
    // Little-endian 32-bit words: BGRx bytes are B, G, R, x.
    match f {
        VideoFormat::BGRx | VideoFormat::BGRA => Some(PixelFormat::BGRX),
        VideoFormat::RGBx | VideoFormat::RGBA => Some(PixelFormat::RGBX),
        _ => None,
    }
}

/// Copies `len` bytes at `start` from a borrowed `memfd` using `pread`.
/// Duplicates the descriptor via `F_DUPFD_CLOEXEC` before constructing a `File`
/// so the caller's descriptor ownership is respected and never closed here.
/// Refuses zero lengths or ranges past the end of the file without mapping
/// memory that could `SIGBUS`.
pub fn copy_from_fd(fd: BorrowedFd<'_>, start: usize, len: usize) -> Option<Vec<u8>> {
    if len == 0 {
        return None;
    }
    let offset = u64::try_from(start).ok()?;
    let file = std::fs::File::from(fd.try_clone_to_owned().ok()?);
    let file_len = file.metadata().ok()?.len();
    pixels::span_in(start, len, file_len)?;
    let mut out = vec![0u8; len];
    file.read_exact_at(&mut out, offset).ok()?;
    Some(out)
}

/// Read `len` bytes starting at `offset` from a PipeWire buffer data block.
/// `linear`: the negotiated format carries the linear modifier, so a DMA-BUF
/// is rows of pixels; a DMA-BUF under any other format is not read.
fn read_buffer(d: &mut spa::buffer::Data, offset: usize, len: usize, linear: bool) -> Result<Vec<u8>, Skip> {
    match d.type_() {
        spa::buffer::DataType::MemPtr => {
            let bytes = d.data().ok_or(Skip::NotMapped)?;
            let end = offset.checked_add(len).ok_or(Skip::ShortBuffer)?;
            bytes.get(offset..end).map(<[u8]>::to_vec).ok_or(Skip::ShortBuffer)
        }
        spa::buffer::DataType::MemFd => {
            let raw = d.as_raw();
            let fd = RawFd::try_from(raw.fd)
                .ok()
                .filter(|&fd| fd >= 0)
                .ok_or(Skip::ShortBuffer)?;
            let start = pixels::buffer_start(raw.mapoffset, raw.maxsize, offset, len).ok_or(Skip::ShortBuffer)?;
            // SAFETY: PipeWire keeps `raw.fd` open for the duration of this dequeued buffer.
            let borrowed = unsafe { BorrowedFd::borrow_raw(fd) };
            copy_from_fd(borrowed, start, len).ok_or(Skip::ShortBuffer)
        }
        spa::buffer::DataType::DmaBuf if linear => read_dmabuf(d.fd(), offset, len).ok_or(Skip::ShortBuffer),
        _ => Err(Skip::NotMapped),
    }
}

/// Copies `len` bytes at `offset` out of a DMA-BUF, mapped read-only and
/// bracketed by `DMA_BUF_IOCTL_SYNC` so the GPU's writes are visible.
/// `PW_STREAM_FLAG_MAP_BUFFERS` maps no DMA-BUF, so `Data::data` is `None`
/// for them. PipeWire's `maxsize` is not a bound for a DMA-BUF (niri sets
/// it to 1), so it is ignored: the bound is the size the buffer itself
/// reports through `lseek(SEEK_END)`. Where that fails, the kernel still
/// refuses a mapping past the buffer's real end.
/// https://docs.pipewire.org/page_dma_buf.html
/// From public #1496 by pdl-clay; maxsize ignored from public #1857 by sx4im.
fn read_dmabuf(fd: i32, offset: usize, len: usize) -> Option<Vec<u8>> {
    const PROT_READ: i32 = 1;
    const MAP_SHARED: i32 = 1;
    const MAP_FAILED: *mut std::ffi::c_void = !0usize as *mut std::ffi::c_void;
    const DMA_BUF_IOCTL_SYNC: std::ffi::c_ulong = 0x4008_6200;
    const DMA_BUF_SYNC_READ: u64 = 1 << 0;
    const DMA_BUF_SYNC_END: u64 = 1 << 2;

    #[repr(C)]
    struct DmaBufSync {
        flags: u64,
    }

    unsafe extern "C" {
        fn mmap(
            addr: *mut std::ffi::c_void,
            length: usize,
            prot: i32,
            flags: i32,
            fd: i32,
            offset: i64,
        ) -> *mut std::ffi::c_void;
        fn munmap(addr: *mut std::ffi::c_void, length: usize) -> i32;
        fn ioctl(fd: i32, request: std::ffi::c_ulong, ...) -> i32;
        fn lseek(fd: i32, offset: i64, whence: i32) -> i64;
    }
    const SEEK_END: i32 = 2;

    let map_len = offset.checked_add(len)?;
    if fd < 0 || len == 0 {
        return None;
    }
    // SAFETY: lseek only reads the descriptor's size; a DMA-BUF's position
    // means nothing and mmap below does not use it.
    let size = unsafe { lseek(fd, 0, SEEK_END) };
    if size >= 0 && u64::try_from(map_len).ok()? > size as u64 {
        return None;
    }
    // SAFETY: fd is the buffer's descriptor, valid while process() runs.
    // The mapping is read-only, at most the buffer's size (the kernel
    // refuses a longer DMA-BUF mapping), and unmapped before returning.
    unsafe {
        let ptr = mmap(std::ptr::null_mut(), map_len, PROT_READ, MAP_SHARED, fd, 0);
        if ptr == MAP_FAILED {
            return None;
        }
        let mut sync = DmaBufSync {
            flags: DMA_BUF_SYNC_READ,
        };
        let _ = ioctl(fd, DMA_BUF_IOCTL_SYNC, &mut sync);
        let bytes = std::slice::from_raw_parts((ptr as *const u8).add(offset), len).to_vec();
        sync.flags = DMA_BUF_SYNC_READ | DMA_BUF_SYNC_END;
        let _ = ioctl(fd, DMA_BUF_IOCTL_SYNC, &mut sync);
        munmap(ptr, map_len);
        Some(bytes)
    }
}

/// One `EnumFormat` pod: 32-bit RGB at any size, and with `linear` the
/// linear DMA-BUF modifier, marked mandatory so only a compositor that
/// shares DMA-BUFs matches it.
fn format_pod(linear: bool) -> Result<Vec<u8>, String> {
    use spa::param::format::FormatProperties;
    let formats = spa::pod::property!(
        FormatProperties::VideoFormat,
        Choice,
        Enum,
        Id,
        VideoFormat::BGRx,
        VideoFormat::BGRx,
        VideoFormat::BGRA,
        VideoFormat::RGBx,
        VideoFormat::RGBA
    );
    let modifier = linear.then(|| spa::pod::Property {
        key: FormatProperties::VideoModifier.as_raw(),
        flags: spa::pod::PropertyFlags::MANDATORY,
        value: spa::pod::Value::Long(MOD_LINEAR),
    });
    format_object(formats, modifier)
}

/// The formats offered after the first two found no common format: for
/// each RGB layout, the DMA-BUF modifiers the GPU imports (`Gpu::modifiers`),
/// mandatory and left for the compositor to fixate (PipeWire's DMA-BUF
/// negotiation), so a compositor that shares only tiled buffers links.
fn tiled_format_pods(mods: &[(VideoFormat, Vec<u64>)]) -> Result<Vec<Vec<u8>>, String> {
    use spa::param::format::FormatProperties;
    let mut out = Vec::new();
    for (format, list) in mods {
        let Some(&default) = list.first() else { continue };
        let modifier = spa::pod::Property {
            key: FormatProperties::VideoModifier.as_raw(),
            flags: spa::pod::PropertyFlags::MANDATORY | spa::pod::PropertyFlags::from_bits_retain(PROP_DONT_FIXATE),
            value: spa::pod::Value::Choice(spa::pod::ChoiceValue::Long(spa::utils::Choice(
                spa::utils::ChoiceFlags::empty(),
                spa::utils::ChoiceEnum::Enum {
                    default: default as i64,
                    alternatives: list.iter().map(|&m| m as i64).collect(),
                },
            ))),
        };
        let format = spa::pod::property!(FormatProperties::VideoFormat, Id, *format);
        out.push(format_object(format, Some(modifier))?);
    }
    Ok(out)
}

/// The RGB layouts offered with tiled modifiers, in order of preference.
const TILED_LAYOUTS: [VideoFormat; 4] = [
    VideoFormat::BGRx,
    VideoFormat::BGRA,
    VideoFormat::RGBx,
    VideoFormat::RGBA,
];

/// DRM fourcc of a PipeWire RGB layout (little-endian words).
fn drm_fourcc(f: VideoFormat) -> Option<u32> {
    let code = match f {
        VideoFormat::BGRx => b"XR24",
        VideoFormat::BGRA => b"AR24",
        VideoFormat::RGBx => b"XB24",
        VideoFormat::RGBA => b"AB24",
        _ => return None,
    };
    Some(u32::from_le_bytes(*code))
}

/// Whether a stream error means the two sides found no common format
/// ("no more input formats", public #1495; "no more output formats", #1977).
fn no_common_format(error: &str) -> bool {
    error.contains("no more input formats") || error.contains("no more output formats")
}

/// One `EnumFormat` object: video, raw, `format`, any size, 0 to
/// MAX_FRAMERATE, and `modifier` when given.
fn format_object(format: spa::pod::Property, modifier: Option<spa::pod::Property>) -> Result<Vec<u8>, String> {
    use spa::param::format::{FormatProperties, MediaSubtype, MediaType};
    let mut properties = vec![
        spa::pod::property!(FormatProperties::MediaType, Id, MediaType::Video),
        spa::pod::property!(FormatProperties::MediaSubtype, Id, MediaSubtype::Raw),
        format,
        spa::pod::property!(
            FormatProperties::VideoSize,
            Choice,
            Range,
            Rectangle,
            spa::utils::Rectangle {
                width: 1920,
                height: 1080
            },
            spa::utils::Rectangle { width: 1, height: 1 },
            spa::utils::Rectangle {
                width: 8192,
                height: 8192
            }
        ),
        spa::pod::property!(
            FormatProperties::VideoFramerate,
            Choice,
            Range,
            Fraction,
            spa::utils::Fraction { num: 5, denom: 1 },
            spa::utils::Fraction { num: 0, denom: 1 },
            spa::utils::Fraction {
                num: MAX_FRAMERATE,
                denom: 1
            }
        ),
    ];
    properties.extend(modifier);
    let obj = spa::pod::Object {
        type_: spa::utils::SpaTypes::ObjectParamFormat.as_raw(),
        id: spa::param::ParamType::EnumFormat.as_raw(),
        properties,
    };
    spa::pod::serialize::PodSerializer::serialize(std::io::Cursor::new(Vec::new()), &spa::pod::Value::Object(obj))
        .map(|v| v.0.into_inner())
        .map_err(|_| "pipewire: format pod".to_string())
}

/// The formats offered, in order of preference: shared memory first, as
/// before #1495, so compositors that offer both keep giving it; then linear
/// DMA-BUF for those that require a modifier.
fn format_pods() -> Result<[Vec<u8>; 2], String> {
    Ok([format_pod(false)?, format_pod(true)?])
}

/// Whether a negotiated format names the linear modifier. A format with no
/// modifier reads as modifier 0 too, so the flag is checked first.
fn is_linear(info: spa::param::video::VideoInfoRaw) -> bool {
    modifier_of(info) == Some(MOD_LINEAR as u64)
}

/// The modifier a negotiated format names, None when it names none.
fn modifier_of(info: spa::param::video::VideoInfoRaw) -> Option<u64> {
    (info.flags().bits() & VIDEO_FLAG_MODIFIER != 0).then(|| info.modifier())
}

/// Advertise `SPA_PARAM_Buffers` (`MemFd | MemPtr`, 1 block, 1..=8 buffers)
/// after format negotiation so compositors allocate CPU-readable buffers.
/// Under a format with a modifier (`dmabuf`: linear, or a tiled one the GPU
/// reads) `DmaBuf` is allowed too: a compositor that requires a modifier
/// only shares DMA-BUFs.
fn negotiate_buffers(stream: &pw::stream::Stream, dmabuf: bool) {
    let data_types: i32 = buffer_types(dmabuf);
    let buf_obj = spa::pod::Object {
        type_: spa::utils::SpaTypes::ObjectParamBuffers.as_raw(),
        id: spa::param::ParamType::Buffers.as_raw(),
        properties: vec![
            spa::pod::Property {
                key: spa::sys::SPA_PARAM_BUFFERS_buffers,
                flags: spa::pod::PropertyFlags::empty(),
                value: spa::pod::Value::Choice(spa::pod::ChoiceValue::Int(spa::utils::Choice(
                    spa::utils::ChoiceFlags::empty(),
                    spa::utils::ChoiceEnum::Range {
                        default: 2,
                        min: 1,
                        max: 8,
                    },
                ))),
            },
            spa::pod::Property {
                key: spa::sys::SPA_PARAM_BUFFERS_blocks,
                flags: spa::pod::PropertyFlags::empty(),
                value: spa::pod::Value::Int(1),
            },
            spa::pod::Property {
                key: spa::sys::SPA_PARAM_BUFFERS_dataType,
                flags: spa::pod::PropertyFlags::empty(),
                value: spa::pod::Value::Choice(spa::pod::ChoiceValue::Int(spa::utils::Choice(
                    spa::utils::ChoiceFlags::empty(),
                    spa::utils::ChoiceEnum::Flags {
                        default: data_types,
                        flags: vec![data_types],
                    },
                ))),
            },
        ],
    };
    if let Ok((cursor, _)) = spa::pod::serialize::PodSerializer::serialize(
        std::io::Cursor::new(Vec::new()),
        &spa::pod::Value::Object(buf_obj),
    ) {
        let bytes = cursor.into_inner();
        if let Some(pod) = Pod::from_bytes(&bytes) {
            let _ = stream.update_params(&mut [pod]);
        }
    }
}

/// The `SPA_PARAM_BUFFERS_dataType` flags: memory the CPU reads directly,
/// plus DMA-BUF under a format with a modifier.
fn buffer_types(dmabuf: bool) -> i32 {
    let mut types: i32 = (1 << spa::buffer::DataType::MemFd.as_raw()) | (1 << spa::buffer::DataType::MemPtr.as_raw());
    if dmabuf {
        types |= 1 << spa::buffer::DataType::DmaBuf.as_raw();
    }
    types
}

struct Negotiated {
    format: Option<PixelFormat>,
    size: [u32; 2],
    active: bool,
    /// The format carries the linear modifier, so a DMA-BUF buffer is rows
    /// of pixels the CPU maps. A DMA-BUF under any other format goes
    /// through the GPU (`gpu`).
    linear: bool,
    /// The modifier the format names (None: none, an implicit layout).
    modifier: Option<u64>,
    /// DRM fourcc of the negotiated layout, for a GPU import.
    fourcc: u32,
}

/// The GPU reader, opened on the PipeWire thread the first time a buffer
/// needs it (or a tiled offer is built), and kept for the stream.
enum GpuState {
    Untried,
    Ready(Box<crate::gpu::Gpu>),
    Failed,
}

impl GpuState {
    fn get(&mut self) -> Option<&mut crate::gpu::Gpu> {
        if matches!(self, GpuState::Untried) {
            *self = match crate::gpu::Gpu::open() {
                Ok(g) => {
                    eprintln!("pipewire: tiled DMA-BUF frames are read through the GPU ({})", g.what);
                    GpuState::Ready(Box::new(g))
                }
                Err(why) => {
                    eprintln!("pipewire: no GPU readback for tiled DMA-BUF frames: {why}");
                    GpuState::Failed
                }
            };
        }
        match self {
            GpuState::Ready(g) => Some(g),
            _ => None,
        }
    }
}

/// What the stream thread does after its loop returns.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Phase {
    /// First connection: shared memory, then linear DMA-BUF.
    First,
    /// The first offers found no common format; reconnect with tiled ones.
    WantTiled,
    /// Reconnected with tiled offers; the old stream's Unconnected is not an end.
    Tiled,
}

impl PipeWireFrames {
    /// `private`: the stream is a Private-mode window, so frames that are not
    /// drawn yet are dropped ([`FrameSlot::private`]).
    pub fn start(fd: zbus::zvariant::OwnedFd, portal_stream: &Stream, private: bool) -> Result<PipeWireFrames, String> {
        let portal_stream = portal_stream.clone();
        let fd: std::os::fd::OwnedFd = fd.into();
        let slot = Arc::new(if private {
            FrameSlot::private()
        } else {
            FrameSlot::new()
        });
        let (stop, stop_rx) = pw::channel::channel::<()>();
        let (ready_tx, ready_rx) = std::sync::mpsc::channel::<Result<(), String>>();
        let state_slot = slot.clone();
        let param_slot = slot.clone();
        let proc_slot = slot.clone();
        let exit_slot = slot.clone();
        std::thread::Builder::new()
            .name("freefall-pipewire".into())
            .spawn(move || {
                let fail = |tx: &std::sync::mpsc::Sender<Result<(), String>>, e: pw::Error| {
                    let _ = tx.send(Err(format!("pipewire: {e}")));
                };
                pw::init();
                // Thread-local state of the tiled fallback (see Phase).
                let gpu = Rc::new(RefCell::new(GpuState::Untried));
                let phase = Rc::new(Cell::new(Phase::First));
                let reconnecting = Rc::new(Cell::new(false));
                let stopped = Rc::new(Cell::new(false));
                let first_error = Rc::new(RefCell::new(String::new()));
                let mainloop = match pw::main_loop::MainLoopRc::new(None) {
                    Ok(m) => m,
                    Err(e) => return fail(&ready_tx, e),
                };
                let context = match pw::context::ContextRc::new(&mainloop, None) {
                    Ok(c) => c,
                    Err(e) => return fail(&ready_tx, e),
                };
                let core = match context.connect_fd_rc(fd, None) {
                    Ok(c) => c,
                    Err(e) => return fail(&ready_tx, e),
                };
                // Stop works from here on, the registry roundtrip included.
                let quit = mainloop.clone();
                let stop_seen = stopped.clone();
                let _stop = stop_rx.attach(mainloop.loop_(), move |_| {
                    stop_seen.set(true);
                    quit.quit();
                });
                let link = match remote_nodes(&mainloop, &core) {
                    Ok(Some(remote)) => link_target(&portal_stream, &remote),
                    Ok(None) => return,
                    Err(e) => Err(format!("pipewire: {e}")),
                };
                let link = match link {
                    Ok(l) => l,
                    Err(e) => {
                        let _ = ready_tx.send(Err(e));
                        return;
                    }
                };
                let mut props = properties! {
                    *pw::keys::MEDIA_TYPE => "Video",
                    *pw::keys::MEDIA_CATEGORY => "Capture",
                    *pw::keys::MEDIA_ROLE => "Screen",
                    DONT_FALLBACK => "true",
                    DONT_RECONNECT => "true",
                };
                let target = match link {
                    Link::Serial(serial) => {
                        props.insert(TARGET_OBJECT, serial.to_string());
                        None
                    }
                    Link::Node(node) => Some(node),
                };
                let stream = match pw::stream::StreamBox::new(&core, "freefall-capture", props) {
                    Ok(s) => s,
                    Err(e) => return fail(&ready_tx, e),
                };
                let state_quit = mainloop.clone();
                let (state_phase, state_reconnecting, state_error) =
                    (phase.clone(), reconnecting.clone(), first_error.clone());
                let proc_gpu = gpu.clone();
                let listener = stream
                    .add_local_listener_with_user_data(Negotiated {
                        format: None,
                        size: [0, 0],
                        active: false,
                        linear: false,
                        modifier: None,
                        fourcc: 0,
                    })
                    .state_changed(move |_, n, _, new| match new {
                        StreamState::Error(msg) if state_phase.get() == Phase::First && no_common_format(&msg) => {
                            // No common format with the shared-memory and linear
                            // offers: try once more with the tiled modifiers the
                            // GPU reads (after the loop returns, below).
                            *state_error.borrow_mut() = msg;
                            state_phase.set(Phase::WantTiled);
                            state_quit.quit();
                        }
                        StreamState::Error(msg) => {
                            // Format negotiation failing ("no more input formats",
                            // public #1495) ends here; no frame would ever come.
                            state_slot.fail(stream_failed(&msg));
                            state_quit.quit();
                        }
                        // The first stream's end while it reconnects with tiled offers.
                        StreamState::Unconnected if state_reconnecting.get() => {}
                        StreamState::Unconnected if n.active => {
                            state_slot
                                .fail("the compositor ended the screen-capture stream; run again to pick a new source");
                            state_quit.quit();
                        }
                        StreamState::Paused | StreamState::Streaming => {
                            state_reconnecting.set(false);
                            n.active = true;
                        }
                        StreamState::Connecting => {
                            n.active = true;
                        }
                        StreamState::Unconnected => {}
                    })
                    .param_changed(move |stream, n, id, param| {
                        if id != spa::param::ParamType::Format.as_raw() {
                            return;
                        }
                        let Some(param) = param else {
                            n.format = None;
                            n.size = [0, 0];
                            n.linear = false;
                            param_slot.clear_frame();
                            return;
                        };
                        let mut info = spa::param::video::VideoInfoRaw::default();
                        if info.parse(param).is_err() {
                            n.format = None;
                            n.size = [0, 0];
                            n.linear = false;
                            param_slot.clear_frame();
                            param_slot.skip(Skip::NoFormat);
                            return;
                        }
                        let next_format = layout(info.format());
                        let next_size = [info.size().width, info.size().height];
                        if next_format.is_none() {
                            n.format = None;
                            n.size = [0, 0];
                            n.linear = false;
                            param_slot.clear_frame();
                            param_slot.skip(Skip::NoFormat);
                            return;
                        }
                        if n.format != next_format || n.size != next_size {
                            param_slot.clear_frame();
                        }
                        n.format = next_format;
                        n.size = next_size;
                        n.linear = is_linear(info);
                        n.modifier = modifier_of(info);
                        n.fourcc = drm_fourcc(info.format()).unwrap_or(0);
                        negotiate_buffers(stream, n.modifier.is_some());
                    })
                    .process(move |stream, n| {
                        // Always dequeue first: leaving a buffer queued can stall the stream.
                        let Some(mut buffer) = stream.dequeue_buffer() else {
                            return;
                        };
                        let Some(format) = n.format else {
                            proc_slot.skip(Skip::NoFormat);
                            return;
                        };
                        let datas = buffer.datas_mut();
                        let Some(d) = datas.first_mut() else {
                            proc_slot.skip(Skip::ShortBuffer);
                            return;
                        };
                        let (offset, size, stride, corrupted) = {
                            let c = d.chunk();
                            (
                                c.offset() as usize,
                                c.size() as usize,
                                c.stride(),
                                c.flags().contains(spa::buffer::ChunkFlags::CORRUPTED),
                            )
                        };
                        if corrupted {
                            proc_slot.skip(Skip::Corrupted);
                            return;
                        }
                        let [w, h] = n.size;
                        let Some(stride) = (if stride > 0 {
                            Some(stride as usize)
                        } else {
                            (w as usize).checked_mul(4)
                        }) else {
                            proc_slot.skip(Skip::ShortBuffer);
                            return;
                        };
                        // A DMA-BUF that is not rows of pixels (a tiled modifier,
                        // or none named): the GPU reads it back. Its chunk
                        // size means nothing here (niri sets 1); EGL checks the
                        // buffer itself.
                        if d.type_() == spa::buffer::DataType::DmaBuf
                            && let DmaBufRoute::Gpu(modifier) = dmabuf_route(n.modifier)
                        {
                            let plane = DmaBufPlane {
                                fd: d.as_raw().fd as i32,
                                offset: offset as u32,
                                stride: stride as u32,
                                width: w,
                                height: h,
                                fourcc: n.fourcc,
                                modifier,
                            };
                            let mut state = proc_gpu.borrow_mut();
                            let reader = state.get().map(|g| g as &mut dyn GpuReadback);
                            match gpu_frame(&plane, reader) {
                                Ok(frame) => proc_slot.put(frame),
                                Err(why) => proc_slot.skip(why),
                            }
                            return;
                        }
                        let Some(need) = pixels::frame_bytes(w as usize, h as usize, stride) else {
                            proc_slot.skip(Skip::ShortBuffer);
                            return;
                        };
                        if size < need {
                            proc_slot.skip(Skip::ShortBuffer);
                            return;
                        }
                        match read_buffer(d, offset, need, n.linear) {
                            Ok(data) => proc_slot.put(RawFrame {
                                width: w,
                                height: h,
                                stride,
                                format,
                                data,
                            }),
                            Err(why) => proc_slot.skip(why),
                        }
                    })
                    .register();
                let _listener = match listener {
                    Ok(l) => l,
                    Err(e) => return fail(&ready_tx, e),
                };
                let pods = match format_pods() {
                    Ok(p) => p,
                    Err(e) => {
                        let _ = ready_tx.send(Err(e));
                        return;
                    }
                };
                let (Some(plain), Some(linear)) = (Pod::from_bytes(&pods[0]), Pod::from_bytes(&pods[1])) else {
                    let _ = ready_tx.send(Err("pipewire: format pod".into()));
                    return;
                };
                let mut params = [plain, linear];
                if let Err(e) = stream.connect(
                    spa::utils::Direction::Input,
                    target,
                    pw::stream::StreamFlags::AUTOCONNECT,
                    &mut params,
                ) {
                    return fail(&ready_tx, e);
                }
                let _ = ready_tx.send(Ok(()));
                mainloop.run();
                if phase.get() == Phase::WantTiled && !stopped.get() {
                    // Only now, after shared memory and linear DMA-BUF found no
                    // common format, is the GPU opened: desktops that share
                    // those never load EGL.
                    let pods = {
                        let mut state = gpu.borrow_mut();
                        let mods: Vec<(VideoFormat, Vec<u64>)> = match state.get() {
                            Some(g) => TILED_LAYOUTS
                                .iter()
                                .filter_map(|&f| {
                                    // One plane only: compressed layouts (AMD DCC,
                                    // Intel CCS) bring a metadata plane not imported here.
                                    let mods = g.modifiers(drm_fourcc(f)?).into_iter().filter(|&m| single_plane(m));
                                    Some((f, mods.collect()))
                                })
                                .collect(),
                            None => Vec::new(),
                        };
                        tiled_format_pods(&mods).unwrap_or_default()
                    };
                    let mut params: Vec<&Pod> = pods.iter().filter_map(|p| Pod::from_bytes(p)).collect();
                    let msg = first_error.borrow().clone();
                    if params.is_empty() {
                        exit_slot.fail(stream_failed(&msg));
                        return;
                    }
                    phase.set(Phase::Tiled);
                    reconnecting.set(true);
                    let _ = stream.disconnect();
                    if let Err(e) = stream.connect(
                        spa::utils::Direction::Input,
                        target,
                        pw::stream::StreamFlags::AUTOCONNECT,
                        &mut params,
                    ) {
                        exit_slot.fail(format!("{} (and with tiled DMA-BUF offers: {e})", stream_failed(&msg)));
                        return;
                    }
                    // disconnect() reported the first stream's end synchronously;
                    // from here an Unconnected is the new stream's end again.
                    reconnecting.set(false);
                    mainloop.run();
                }
                exit_slot.fail("the screen-capture stream stopped");
            })
            .map_err(|e| format!("pipewire thread: {e}"))?;
        ready_rx.recv().map_err(|_| "pipewire thread ended".to_string())??;
        Ok(PipeWireFrames { slot, stop })
    }
}

/// The nodes the portal's PipeWire remote lists, after one core roundtrip.
/// `None` when the loop was stopped first.
fn remote_nodes(
    mainloop: &pw::main_loop::MainLoopRc,
    core: &pw::core::CoreRc,
) -> Result<Option<Vec<RemoteNode>>, pw::Error> {
    let registry = core.get_registry_rc()?;
    let nodes = Rc::new(RefCell::new(Vec::new()));
    let seen = nodes.clone();
    let _registry_listener = registry
        .add_listener_local()
        .global(move |g| {
            if g.type_ == pw::types::ObjectType::Node {
                let serial = g.props.and_then(|p| p.get(OBJECT_SERIAL)).and_then(|s| s.parse().ok());
                seen.borrow_mut().push(RemoteNode { id: g.id, serial });
            }
        })
        .register();
    let done = Rc::new(RefCell::new(false));
    let pending = core.sync(0)?;
    let (flag, quit) = (done.clone(), mainloop.clone());
    let _core_listener = core
        .add_listener_local()
        .done(move |id, seq| {
            if id == pw::core::PW_ID_CORE && seq == pending {
                *flag.borrow_mut() = true;
                quit.quit();
            }
        })
        .register();
    mainloop.run();
    if !*done.borrow() {
        return Ok(None);
    }
    Ok(Some(nodes.take()))
}

#[cfg(test)]
mod tests {
    use std::io::Write;
    use std::os::fd::AsFd;

    use super::*;
    use spa::param::format::FormatProperties;
    use spa::pod::deserialize::PodDeserializer;
    use spa::pod::{Property, PropertyFlags, Value};

    #[test]
    fn copies_fd_ranges_safely_without_closing_descriptor() {
        let path = std::env::temp_dir().join(format!("freefall-pw-test-{}", std::process::id()));
        std::fs::File::create(&path)
            .unwrap()
            .write_all(&(0u8..100).collect::<Vec<_>>())
            .unwrap();
        let f = std::fs::File::open(&path).unwrap();
        let fd = f.as_fd();
        assert_eq!(copy_from_fd(fd, 10, 5), Some(vec![10, 11, 12, 13, 14]));
        // Reading again proves the borrowed fd was not closed and offset was untouched.
        assert_eq!(copy_from_fd(fd, 95, 5), Some(vec![95, 96, 97, 98, 99]));
        // Past the end of the file or empty length: safely refused.
        assert_eq!(copy_from_fd(fd, 98, 5), None);
        assert_eq!(copy_from_fd(fd, 0, 0), None);
        drop(f);
        let _ = std::fs::remove_file(&path);
    }

    fn properties(bytes: &[u8]) -> (u32, Vec<Property>) {
        let (_, value) = PodDeserializer::deserialize_from::<Value>(bytes).expect("pod parses");
        let Value::Object(obj) = value else {
            panic!("not an object: {value:?}")
        };
        assert_eq!(obj.type_, spa::utils::SpaTypes::ObjectParamFormat.as_raw());
        (obj.id, obj.properties)
    }

    fn find(props: &[Property], key: FormatProperties) -> Option<&Property> {
        props.iter().find(|p| p.key == key.as_raw())
    }

    #[test]
    fn the_plain_format_is_offered_first_and_linear_dma_buf_second() {
        // public #1495: niri marks Video:modifier mandatory, so an offer
        // without one never links. Both offers keep the same RGB layouts.
        let [plain, linear] = format_pods().unwrap();
        for bytes in [&plain, &linear] {
            let (id, props) = properties(bytes);
            assert_eq!(id, spa::param::ParamType::EnumFormat.as_raw());
            let Some(Property {
                value: Value::Choice(spa::pod::ChoiceValue::Id(choice)),
                ..
            }) = find(&props, FormatProperties::VideoFormat)
            else {
                panic!("no VideoFormat choice: {props:?}")
            };
            let spa::utils::ChoiceEnum::Enum { alternatives, .. } = &choice.1 else {
                panic!("VideoFormat is not an enum: {choice:?}")
            };
            let formats: Vec<_> = alternatives.iter().map(|id| VideoFormat::from_raw(id.0)).collect();
            assert_eq!(
                formats,
                [
                    VideoFormat::BGRx,
                    VideoFormat::BGRA,
                    VideoFormat::RGBx,
                    VideoFormat::RGBA
                ]
            );
            for f in formats {
                assert!(layout(f).is_some(), "{f:?} offered but not readable");
            }
        }
        let (_, plain) = properties(&plain);
        assert!(find(&plain, FormatProperties::VideoModifier).is_none());

        let (_, linear) = properties(&linear);
        let modifier = find(&linear, FormatProperties::VideoModifier).expect("modifier offered");
        // Linear only: a tiled or implicit layout would be read as garbage.
        assert_eq!(modifier.value, Value::Long(MOD_LINEAR));
        assert!(modifier.flags.contains(PropertyFlags::MANDATORY));
    }

    fn negotiated(modifier: Option<i64>) -> spa::param::video::VideoInfoRaw {
        use spa::param::format::{MediaSubtype, MediaType};
        let mut properties = vec![
            spa::pod::property!(FormatProperties::MediaType, Id, MediaType::Video),
            spa::pod::property!(FormatProperties::MediaSubtype, Id, MediaSubtype::Raw),
            spa::pod::property!(FormatProperties::VideoFormat, Id, VideoFormat::BGRx),
            spa::pod::property!(
                FormatProperties::VideoSize,
                Rectangle,
                spa::utils::Rectangle {
                    width: 640,
                    height: 480
                }
            ),
        ];
        if let Some(m) = modifier {
            properties.push(Property::new(FormatProperties::VideoModifier.as_raw(), Value::Long(m)));
        }
        let obj = spa::pod::Object {
            type_: spa::utils::SpaTypes::ObjectParamFormat.as_raw(),
            id: spa::param::ParamType::Format.as_raw(),
            properties,
        };
        let bytes =
            spa::pod::serialize::PodSerializer::serialize(std::io::Cursor::new(Vec::new()), &Value::Object(obj))
                .unwrap()
                .0
                .into_inner();
        let mut info = spa::param::video::VideoInfoRaw::default();
        info.parse(Pod::from_bytes(&bytes).unwrap()).unwrap();
        assert_eq!(info.size().width, 640);
        info
    }

    #[test]
    fn only_a_linear_modifier_lets_a_dma_buf_be_read() {
        assert!(is_linear(negotiated(Some(MOD_LINEAR))));
        // No modifier (shared memory, or an implicit DMA-BUF layout).
        assert!(!is_linear(negotiated(None)));
        // DRM_FORMAT_MOD_INVALID and a tiled modifier (I915_FORMAT_MOD_X_TILED).
        assert!(!is_linear(negotiated(Some(0x00ff_ffff_ffff_ffff))));
        assert!(!is_linear(negotiated(Some(0x0100_0000_0000_0001))));
    }

    #[test]
    fn a_mapped_buffer_copies_only_the_asked_bytes() {
        // A plain file maps like a DMA-BUF; the sync ioctl fails on it and
        // is ignored, as on a buffer that needs no sync.
        use std::os::fd::AsRawFd;
        let path = std::env::temp_dir().join(format!("freefall-dmabuf-{}", std::process::id()));
        let mut file = std::fs::File::create(&path).unwrap();
        let bytes: Vec<u8> = (0..=255).cycle().take(8192).collect();
        file.write_all(&bytes).unwrap();
        let file = std::fs::File::open(&path).unwrap();
        let fd = file.as_raw_fd();
        assert_eq!(read_dmabuf(fd, 10, 20).unwrap(), bytes[10..30]);
        assert_eq!(read_dmabuf(fd, 4096, 4096).unwrap(), bytes[4096..]);
        // Past the buffer's own size, empty, no descriptor, or overflowing:
        // nothing is mapped.
        assert_eq!(read_dmabuf(fd, 4096, 4097), None);
        assert_eq!(read_dmabuf(fd, 0, 0), None);
        assert_eq!(read_dmabuf(-1, 0, 4), None);
        assert_eq!(read_dmabuf(fd, usize::MAX, 2), None);
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn dma_buf_buffers_are_allowed_only_under_the_linear_format() {
        let dma = 1 << spa::buffer::DataType::DmaBuf.as_raw();
        let cpu = (1 << spa::buffer::DataType::MemFd.as_raw()) | (1 << spa::buffer::DataType::MemPtr.as_raw());
        assert_eq!(buffer_types(false), cpu);
        assert_eq!(buffer_types(true), cpu | dma);
    }

    #[test]
    fn a_tiled_modifier_routes_its_dma_buf_to_the_gpu() {
        // The negotiated modifier decides; none named is an implicit layout.
        const X_TILED: u64 = 0x0100_0000_0000_0001;
        assert_eq!(modifier_of(negotiated(Some(X_TILED as i64))), Some(X_TILED));
        assert_eq!(
            dmabuf_route(modifier_of(negotiated(Some(X_TILED as i64)))),
            DmaBufRoute::Gpu(X_TILED)
        );
        assert_eq!(
            dmabuf_route(modifier_of(negotiated(Some(MOD_LINEAR)))),
            DmaBufRoute::Map
        );
        assert_eq!(
            dmabuf_route(modifier_of(negotiated(None))),
            DmaBufRoute::Gpu(crate::frames::MOD_INVALID)
        );
    }

    #[test]
    fn tiled_offers_name_each_layout_with_the_gpus_modifiers_left_to_fixate() {
        const X_TILED: u64 = 0x0100_0000_0000_0001;
        const Y_TILED: u64 = 0x0100_0000_0000_0002;
        let pods = tiled_format_pods(&[
            (VideoFormat::BGRx, vec![X_TILED, Y_TILED, 0]),
            (VideoFormat::BGRA, vec![]),
            (VideoFormat::RGBx, vec![Y_TILED]),
        ])
        .unwrap();
        // A layout the GPU imports no modifier for is not offered.
        assert_eq!(pods.len(), 2);
        let (id, props) = properties(&pods[0]);
        assert_eq!(id, spa::param::ParamType::EnumFormat.as_raw());
        assert_eq!(
            find(&props, FormatProperties::VideoFormat).unwrap().value,
            Value::Id(spa::utils::Id(VideoFormat::BGRx.as_raw()))
        );
        let m = find(&props, FormatProperties::VideoModifier).expect("modifier offered");
        assert!(
            m.flags
                .contains(PropertyFlags::MANDATORY | PropertyFlags::from_bits_retain(PROP_DONT_FIXATE))
        );
        let Value::Choice(spa::pod::ChoiceValue::Long(choice)) = &m.value else {
            panic!("modifier is not a choice: {:?}", m.value)
        };
        let spa::utils::ChoiceEnum::Enum { default, alternatives } = &choice.1 else {
            panic!("not an enum: {choice:?}")
        };
        assert_eq!(*default, X_TILED as i64);
        assert_eq!(alternatives, &[X_TILED as i64, Y_TILED as i64, 0]);
        let (_, props) = properties(&pods[1]);
        assert_eq!(
            find(&props, FormatProperties::VideoFormat).unwrap().value,
            Value::Id(spa::utils::Id(VideoFormat::RGBx.as_raw()))
        );
    }

    #[test]
    fn only_a_format_mismatch_reconnects_with_tiled_offers() {
        assert!(no_common_format("no more input formats"));
        assert!(no_common_format("error no more output formats (-22)"));
        assert!(!no_common_format("connection refused"));
        assert_eq!(drm_fourcc(VideoFormat::BGRx), Some(u32::from_le_bytes(*b"XR24")));
        assert_eq!(drm_fourcc(VideoFormat::RGBA), Some(u32::from_le_bytes(*b"AB24")));
        assert_eq!(drm_fourcc(VideoFormat::NV12), None);
        for f in TILED_LAYOUTS {
            assert!(drm_fourcc(f).is_some() && layout(f).is_some(), "{f:?}");
        }
    }
}
