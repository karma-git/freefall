//! The newest frame of a capture stream, shared between the thread that
//! receives frames (PipeWire) and the session that grabs them.
//!
//! Pure, so it is tested on any OS. The stream thread [`FrameSlot::put`]s
//! every frame it can read, [`FrameSlot::skip`]s every buffer it cannot with
//! the reason, [`FrameSlot::clear_frame`]s stale frames on renegotiation, and
//! [`FrameSlot::fail`]s the slot when the stream errors or ends. The session
//! waits for a valid frame via [`FrameSlot::wait_frame`], waking immediately
//! on arrival or stream failure.
//!
//! A slot made with [`FrameSlot::private`] backs a Private-mode window stream
//! and fails closed: a frame whose pixels are all black (a window buffer the
//! compositor has not drawn into yet) is dropped on arrival, and it also drops
//! the frame kept before it. Waiters only ever get a frame that shows something,
//! so an undrawn window never leaves the client.

use std::sync::{Condvar, Mutex};
use std::time::{Duration, Instant};

use crate::pixels::{self, PixelFormat};

/// One frame in a 32-bit RGB layout, rows `stride` bytes apart.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RawFrame {
    pub width: u32,
    pub height: u32,
    pub stride: usize,
    pub format: PixelFormat,
    pub data: Vec<u8>,
}

/// Why a buffer from the compositor did not become a frame.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Skip {
    /// The stream agreed on no supported 32-bit RGB format.
    NoFormat,
    /// The buffer has no memory the CPU can read (for example DMA-BUF).
    NotMapped,
    /// The buffer is smaller than the negotiated size or stride says.
    ShortBuffer,
    /// The compositor marked the buffer as corrupted.
    Corrupted,
    /// Private mode: the picked window's frame was all black (not drawn yet).
    Undrawn,
    /// A tiled (or implicit-layout) DMA-BUF that the GPU could not read back.
    GpuRead,
}

impl Skip {
    pub fn explain(self) -> &'static str {
        match self {
            Skip::NoFormat => "the compositor offered no supported 32-bit RGB format (BGRx, BGRA, RGBx, RGBA)",
            Skip::NotMapped => {
                "the compositor sent buffers the CPU cannot read (for example a DMA-BUF that is not linear)"
            }
            Skip::ShortBuffer => "the compositor sent buffers smaller than the negotiated frame size",
            Skip::Corrupted => "the compositor marked every buffer as corrupted",
            Skip::Undrawn => {
                "the picked window has not been drawn yet (every frame was black), so Private mode sent nothing"
            }
            Skip::GpuRead => {
                "the compositor sent tiled DMA-BUF frames and the GPU could not read them back (Freefall needs \
                 libEGL and libGLESv2 with EGL_EXT_image_dma_buf_import for those)"
            }
        }
    }
}

// ------------------------------------------------------------------ DMA-BUF

/// `DRM_FORMAT_MOD_LINEAR`: rows of pixels the CPU maps and copies itself.
pub const MOD_LINEAR: u64 = 0;
/// `DRM_FORMAT_MOD_INVALID`: an implicit layout that only the driver knows.
pub const MOD_INVALID: u64 = 0x00ff_ffff_ffff_ffff;

/// Whether buffers with `modifier` are one plane, the only kind imported
/// here (one PipeWire data block, EGL plane 0). Compressed layouts carry an
/// extra metadata plane: AMD's DCC, Intel's CCS. Unknown vendors are left
/// out rather than guessed.
pub fn single_plane(modifier: u64) -> bool {
    const INTEL: u64 = 0x01;
    const AMD: u64 = 0x02;
    const NVIDIA: u64 = 0x03;
    const AMD_DCC: u64 = 1 << 13;
    match modifier >> 56 {
        0 => modifier == MOD_LINEAR,
        // X, Y, Yf and 4 tiled; every other Intel code is a CCS variant.
        INTEL => matches!(modifier & 0x00ff_ffff_ffff_ffff, 1 | 2 | 3 | 9),
        AMD => modifier & AMD_DCC == 0,
        // Block-linear layouts, one plane each.
        NVIDIA => true,
        _ => false,
    }
}

/// One single-plane DMA-BUF as PipeWire hands it over.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct DmaBufPlane {
    pub fd: i32,
    pub offset: u32,
    pub stride: u32,
    pub width: u32,
    pub height: u32,
    /// DRM fourcc of the buffer (`XR24` for BGRx and so on).
    pub fourcc: u32,
    pub modifier: u64,
}

/// Reads a DMA-BUF that is not plain rows (tiled, compressed or implicit)
/// through the GPU, as rows of pixels.
pub trait GpuReadback {
    fn read(&mut self, plane: &DmaBufPlane) -> Result<RawFrame, String>;
}

/// How a DMA-BUF's pixels get out.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum DmaBufRoute {
    /// Linear: mapped read-only and copied by the CPU.
    Map,
    /// Any other layout: through the GPU ([`GpuReadback`]), with this modifier.
    Gpu(u64),
}

/// The route for a DMA-BUF under a format with `modifier` (None: the format
/// named none, so the layout is implicit).
pub fn dmabuf_route(modifier: Option<u64>) -> DmaBufRoute {
    match modifier {
        Some(MOD_LINEAR) => DmaBufRoute::Map,
        Some(m) => DmaBufRoute::Gpu(m),
        None => DmaBufRoute::Gpu(MOD_INVALID),
    }
}

/// A frame from a DMA-BUF the CPU cannot read as rows, through `gpu`. No
/// reader (no EGL on this desktop), a failed read, or a frame of another
/// size than the plane is a skipped buffer, never garbage pixels.
pub fn gpu_frame(plane: &DmaBufPlane, gpu: Option<&mut dyn GpuReadback>) -> Result<RawFrame, Skip> {
    let frame = gpu.ok_or(Skip::GpuRead)?.read(plane).map_err(|_| Skip::GpuRead)?;
    let fits = frame.width == plane.width
        && frame.height == plane.height
        && pixels::frame_bytes(frame.width as usize, frame.height as usize, frame.stride)
            .is_some_and(|need| frame.data.len() >= need);
    if fits { Ok(frame) } else { Err(Skip::GpuRead) }
}

#[derive(Default)]
struct State {
    frame: Option<RawFrame>,
    skipped: Option<Skip>,
    error: Option<String>,
}

/// The newest frame, why the last unreadable buffer was skipped, and any
/// terminal stream error.
#[derive(Default)]
pub struct FrameSlot {
    state: Mutex<State>,
    changed: Condvar,
    /// Private mode: keep only frames that are drawn ([`pixels::is_drawn`]).
    require_drawn: bool,
}

fn format_timeout(timeout: Duration) -> String {
    if timeout.subsec_nanos() == 0 {
        format!("{} s", timeout.as_secs())
    } else {
        format!("{} ms", timeout.as_millis())
    }
}

impl FrameSlot {
    pub fn new() -> FrameSlot {
        FrameSlot::default()
    }

    /// A slot for a Private-mode window stream: it drops every frame that is
    /// not drawn, and the frame kept before it, so nothing undrawn is served.
    pub fn private() -> FrameSlot {
        FrameSlot {
            require_drawn: true,
            ..FrameSlot::default()
        }
    }

    /// Store `frame` as the newest valid frame unless the stream has already
    /// failed. A private slot drops a frame that is not drawn instead, and
    /// forgets the frame it kept, so a waiter waits for a drawn one.
    pub fn put(&self, frame: RawFrame) {
        let drawn = !self.require_drawn || pixels::is_drawn(&frame.data, frame.width, frame.height, frame.stride);
        if let Ok(mut s) = self.state.lock() {
            if s.error.is_some() {
                return;
            }
            if !drawn {
                s.frame = None;
                s.skipped = Some(Skip::Undrawn);
                return;
            }
            s.frame = Some(frame);
            s.skipped = None;
        }
        self.changed.notify_all();
    }

    /// Record why a buffer was skipped.
    pub fn skip(&self, why: Skip) {
        if let Ok(mut s) = self.state.lock()
            && s.error.is_none()
        {
            s.skipped = Some(why);
        }
    }

    /// Drop any cached frame so stale pixels are not returned after a source,
    /// format, or size change.
    pub fn clear_frame(&self) {
        if let Ok(mut s) = self.state.lock() {
            s.frame = None;
        }
    }

    /// Mark the stream as failed or ended, dropping any stale frame and waking
    /// every waiter immediately.
    pub fn fail(&self, reason: impl Into<String>) {
        if let Ok(mut s) = self.state.lock() {
            s.frame = None;
            if s.error.is_none() {
                s.error = Some(reason.into());
            }
        }
        self.changed.notify_all();
    }

    /// Dimensions of the newest frame without cloning its pixel buffer, or the
    /// terminal stream error if the stream failed.
    pub fn latest_size(&self) -> Result<Option<[u32; 2]>, String> {
        let s = self.state.lock().map_err(|_| "frame slot poisoned".to_string())?;
        if let Some(err) = &s.error {
            return Err(err.clone());
        }
        Ok(s.frame.as_ref().map(|f| [f.width, f.height]))
    }

    /// A copy of the newest frame, or the terminal stream error if the stream failed.
    pub fn latest(&self) -> Result<Option<RawFrame>, String> {
        let s = self.state.lock().map_err(|_| "frame slot poisoned".to_string())?;
        if let Some(err) = &s.error {
            return Err(err.clone());
        }
        Ok(s.frame.clone())
    }

    /// Wait until a valid frame is available or the stream fails, for at most `timeout`.
    pub fn wait_frame(&self, timeout: Duration) -> Result<RawFrame, String> {
        let deadline = Instant::now() + timeout;
        let mut s = self.state.lock().map_err(|_| "frame slot poisoned".to_string())?;
        loop {
            if let Some(err) = &s.error {
                return Err(err.clone());
            }
            if let Some(frame) = &s.frame {
                return Ok(frame.clone());
            }
            let left = deadline.saturating_duration_since(Instant::now());
            if left.is_zero() {
                let waited = format_timeout(timeout);
                return Err(match s.skipped {
                    Some(why) => format!("no frame from the compositor in {waited}: {}", why.explain()),
                    None => format!("no frame from the compositor in {waited} (the stream sent no buffers)"),
                });
            }
            s = self
                .changed
                .wait_timeout(s, left)
                .map_err(|_| "frame slot poisoned".to_string())?
                .0;
        }
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use super::*;

    fn sample_frame(w: u32, h: u32) -> RawFrame {
        RawFrame {
            width: w,
            height: h,
            stride: w as usize * 4,
            format: PixelFormat::BGRX,
            data: [1, 2, 3, 0].repeat((w * h) as usize),
        }
    }

    fn black_frame(w: u32, h: u32) -> RawFrame {
        RawFrame {
            data: [0, 0, 0, 0xff].repeat((w * h) as usize),
            ..sample_frame(w, h)
        }
    }

    /// `I915_FORMAT_MOD_X_TILED`, a real non-linear modifier.
    const X_TILED: u64 = 0x0100_0000_0000_0001;
    const XR24: u32 = u32::from_le_bytes(*b"XR24");

    /// A stand-in for the GPU: it holds the bytes behind the DMA-BUF in a
    /// tiled layout (tiles of TW x TH pixels, tile after tile, rows inside a
    /// tile) and reads them back as rows, the way EGL plus glReadPixels does.
    struct FakeGpu {
        tiled: Vec<u8>,
        reads: Vec<DmaBufPlane>,
    }
    const TW: usize = 4;
    const TH: usize = 2;

    fn tile_index(x: usize, y: usize, w: usize) -> usize {
        let tiles_per_row = w / TW;
        let tile = (y / TH) * tiles_per_row + x / TW;
        (tile * TW * TH + (y % TH) * TW + x % TW) * 4
    }

    impl GpuReadback for FakeGpu {
        fn read(&mut self, plane: &DmaBufPlane) -> Result<RawFrame, String> {
            self.reads.push(*plane);
            let (w, h) = (plane.width as usize, plane.height as usize);
            let mut rows = vec![0u8; w * h * 4];
            for y in 0..h {
                for x in 0..w {
                    let at = tile_index(x, y, w);
                    rows[(y * w + x) * 4..][..4].copy_from_slice(&self.tiled[at..at + 4]);
                }
            }
            Ok(RawFrame {
                width: plane.width,
                height: plane.height,
                stride: w * 4,
                format: PixelFormat::RGBX,
                data: rows,
            })
        }
    }

    #[test]
    fn a_tiled_dma_buf_becomes_a_frame_through_the_gpu() {
        // A compositor that shares only tiled DMA-BUFs (public #967,
        // #1977). The CPU would read tiles as garbage rows; the GPU reads them.
        let (w, h) = (8usize, 4usize);
        let pixel = |x: usize, y: usize| [x as u8 * 10, y as u8 * 10, 7, 0xff];
        let mut tiled = vec![0u8; w * h * 4];
        for y in 0..h {
            for x in 0..w {
                let at = tile_index(x, y, w);
                tiled[at..at + 4].copy_from_slice(&pixel(x, y));
            }
        }
        let plane = DmaBufPlane {
            fd: 42,
            offset: 0,
            stride: 256,
            width: w as u32,
            height: h as u32,
            fourcc: XR24,
            modifier: X_TILED,
        };
        assert_eq!(dmabuf_route(Some(X_TILED)), DmaBufRoute::Gpu(X_TILED));
        let mut gpu = FakeGpu {
            tiled,
            reads: Vec::new(),
        };
        let frame = gpu_frame(&plane, Some(&mut gpu)).expect("a frame");
        assert_eq!(gpu.reads, [plane]);
        assert_eq!([frame.width, frame.height], [8, 4]);
        for y in 0..h {
            for x in 0..w {
                assert_eq!(frame.data[(y * w + x) * 4..][..4], pixel(x, y), "pixel {x},{y}");
            }
        }
        // It goes into the slot like any other frame.
        let slot = FrameSlot::new();
        slot.put(frame);
        assert!(slot.wait_frame(Duration::from_millis(20)).is_ok());
    }

    #[test]
    fn only_a_linear_dma_buf_is_read_by_the_cpu() {
        assert_eq!(dmabuf_route(Some(MOD_LINEAR)), DmaBufRoute::Map);
        // A format without a modifier that still brings a DMA-BUF: implicit layout.
        assert_eq!(dmabuf_route(None), DmaBufRoute::Gpu(MOD_INVALID));
    }

    #[test]
    fn only_single_plane_modifiers_are_offered() {
        // Linear, Intel X/Y/Yf/4 tiled, AMD without DCC, NVIDIA block linear.
        for m in [MOD_LINEAR, X_TILED, 0x0100_0000_0000_0002, 0x0100_0000_0000_0009] {
            assert!(single_plane(m), "{m:#x}");
        }
        assert!(single_plane(0x0200_0000_0000_1e01)); // AMD GFX9 64K_S_X, no DCC bit
        assert!(single_plane(0x0300_0000_0060_6015)); // NVIDIA 16Bx2 block linear
        // Intel Y_TILED_CCS and 4_TILED_DG2_RC_CCS, AMD with DCC: an extra plane.
        for m in [0x0100_0000_0000_0004, 0x0100_0000_0000_000a, 0x0200_0000_0000_3e01] {
            assert!(!single_plane(m), "{m:#x}");
        }
        // The implicit layout and an unknown vendor (Arm AFBC) are not offered.
        assert!(!single_plane(MOD_INVALID));
        assert!(!single_plane(0x0800_0000_0000_0001));
    }

    #[test]
    fn without_a_working_gpu_a_tiled_buffer_is_skipped_with_the_reason() {
        let plane = DmaBufPlane {
            fd: 3,
            offset: 0,
            stride: 32,
            width: 8,
            height: 4,
            fourcc: XR24,
            modifier: X_TILED,
        };
        assert_eq!(gpu_frame(&plane, None), Err(Skip::GpuRead));
        struct Broken;
        impl GpuReadback for Broken {
            fn read(&mut self, _: &DmaBufPlane) -> Result<RawFrame, String> {
                Err("eglCreateImageKHR failed".into())
            }
        }
        assert_eq!(gpu_frame(&plane, Some(&mut Broken)), Err(Skip::GpuRead));
        // A reader that returns another size is not trusted either.
        struct Wrong;
        impl GpuReadback for Wrong {
            fn read(&mut self, _: &DmaBufPlane) -> Result<RawFrame, String> {
                Ok(RawFrame {
                    width: 4,
                    height: 4,
                    stride: 16,
                    format: PixelFormat::RGBX,
                    data: vec![1; 64],
                })
            }
        }
        assert_eq!(gpu_frame(&plane, Some(&mut Wrong)), Err(Skip::GpuRead));
    }

    #[test]
    fn private_slot_never_serves_an_undrawn_window_frame() {
        // The compositor's first buffers for a window are all black.
        let slot = Arc::new(FrameSlot::private());
        slot.put(black_frame(2, 2));
        assert_eq!(slot.latest().unwrap(), None);
        let err = slot.wait_frame(Duration::from_millis(20)).unwrap_err();
        assert!(err.contains("not been drawn"), "{err}");

        // The first drawn frame is the first one a waiter gets.
        let sender = slot.clone();
        let t = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(30));
            sender.put(black_frame(2, 2));
            sender.put(sample_frame(2, 2));
        });
        assert_eq!(slot.wait_frame(Duration::from_secs(5)).unwrap(), sample_frame(2, 2));
        t.join().unwrap();

        // A black frame after a drawn one drops both: fail closed, not stale.
        slot.put(black_frame(2, 2));
        assert_eq!(slot.latest().unwrap(), None);
        assert!(slot.wait_frame(Duration::ZERO).unwrap_err().contains("not been drawn"));
    }

    #[test]
    fn full_screen_slot_keeps_black_frames() {
        let slot = FrameSlot::new();
        slot.put(black_frame(2, 2));
        assert_eq!(slot.wait_frame(Duration::ZERO).unwrap(), black_frame(2, 2));
    }

    #[test]
    fn waits_for_a_frame_that_arrives_after_connect() {
        let slot = Arc::new(FrameSlot::new());
        assert_eq!(slot.latest().unwrap(), None);
        let sender = slot.clone();
        let t = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(40));
            sender.put(sample_frame(2, 1));
        });
        let got = slot.wait_frame(Duration::from_secs(5)).unwrap();
        assert_eq!(got, sample_frame(2, 1));
        assert_eq!(slot.latest().unwrap(), Some(sample_frame(2, 1)));
        assert_eq!(slot.latest_size().unwrap(), Some([2, 1]));
        t.join().unwrap();
    }

    #[test]
    fn returns_immediately_when_frame_already_present() {
        let slot = FrameSlot::new();
        slot.put(sample_frame(1, 1));
        assert_eq!(slot.wait_frame(Duration::ZERO).unwrap(), sample_frame(1, 1));
    }

    #[test]
    fn exits_promptly_on_stream_failure() {
        let slot = Arc::new(FrameSlot::new());
        let sender = slot.clone();
        let start = Instant::now();
        let t = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(30));
            sender.fail("stream closed");
        });
        let err = slot.wait_frame(Duration::from_secs(5)).unwrap_err();
        assert_eq!(err, "stream closed");
        assert!(start.elapsed() < Duration::from_secs(1), "woke promptly on failure");
        // Late puts after failure are ignored and stale frames stay cleared.
        slot.put(sample_frame(1, 1));
        assert_eq!(slot.latest().unwrap_err(), "stream closed");
        t.join().unwrap();
    }

    #[test]
    fn timeout_reports_skip_reason_or_no_buffers() {
        let empty = FrameSlot::new();
        let err = empty.wait_frame(Duration::from_millis(20)).unwrap_err();
        assert!(err.contains("sent no buffers"), "{err}");

        for (skip, expected) in [
            (Skip::NoFormat, "32-bit RGB"),
            (Skip::NotMapped, "DMA-BUF"),
            (Skip::ShortBuffer, "smaller than the negotiated"),
            (Skip::Corrupted, "corrupted"),
            (Skip::GpuRead, "tiled DMA-BUF"),
        ] {
            let slot = FrameSlot::new();
            slot.skip(skip);
            let err = slot.wait_frame(Duration::from_millis(20)).unwrap_err();
            assert!(err.contains(expected), "{skip:?}: {err}");
        }
    }

    #[test]
    fn clear_frame_drops_stale_pixels_until_replacement_arrives() {
        let slot = Arc::new(FrameSlot::new());
        slot.put(sample_frame(1, 1));
        slot.clear_frame();
        assert_eq!(slot.latest().unwrap(), None);

        let sender = slot.clone();
        let t = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(30));
            sender.put(sample_frame(2, 2));
        });
        let got = slot.wait_frame(Duration::from_secs(2)).unwrap();
        assert_eq!((got.width, got.height), (2, 2));
        t.join().unwrap();
    }

    #[test]
    fn fail_clears_existing_frame_and_preserves_first_error() {
        let slot = FrameSlot::new();
        slot.put(sample_frame(1, 1));
        slot.fail("compositor ended stream");
        slot.fail("loop ended");
        assert_eq!(slot.latest().unwrap_err(), "compositor ended stream");
        assert_eq!(slot.latest_size().unwrap_err(), "compositor ended stream");
        assert_eq!(slot.wait_frame(Duration::ZERO).unwrap_err(), "compositor ended stream");
    }
}
