use smithay_client_toolkit::shell::WaylandSurface;
use std::collections::{HashMap, HashSet};
use std::fs;
use std::io::{ErrorKind, IoSlice, IoSliceMut, Read, Write};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::io::{AsFd, AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use nix::sys::signal::{sigaction, SaFlags, SigAction, SigHandler, SigSet, Signal};
use nix::sys::socket::{
    connect, recvmsg, sendmsg, setsockopt, socket, sockopt::SendTimeout, AddressFamily,
    ControlMessageOwned, MsgFlags, SockFlag, SockType, UnixAddr, VsockAddr,
};
use nix::sys::time::TimeVal;
use smithay_client_toolkit::{
    compositor::{CompositorHandler, CompositorState},
    delegate_compositor, delegate_keyboard, delegate_output, delegate_pointer,
    delegate_registry, delegate_seat, delegate_shm, delegate_xdg_shell, delegate_xdg_window,
    output::{OutputHandler, OutputState},
    registry::{ProvidesRegistryState, RegistryState},
    registry_handlers,
    reexports::{
        calloop::{generic::Generic, EventLoop, Interest, Mode, PostAction},
        calloop_wayland_source::WaylandSource,
    },
    seat::{
        keyboard::{KeyEvent, KeyboardHandler, Keysym, Modifiers},
        pointer::{PointerEvent, PointerEventKind, PointerHandler},
        Capability, SeatHandler, SeatState,
    },
    shell::xdg::{
        window::{Window, WindowConfigure, WindowDecorations, WindowHandler},
        XdgShell,
    },
    shm::{ShmHandler, Shm},
};

use wayland_client::protocol::wl_data_device;
use wayland_client::protocol::wl_data_device::WlDataDevice;
use wayland_client::{
    protocol::{
        wl_buffer::WlBuffer,
        wl_data_device_manager::{DndAction, WlDataDeviceManager},
        wl_data_offer::WlDataOffer,
        wl_data_source::{self, WlDataSource},
        wl_keyboard::WlKeyboard,
        wl_output::WlOutput,
        wl_pointer::WlPointer,
        wl_seat::WlSeat,
        wl_shm,
        wl_shm_pool::WlShmPool,
        wl_surface::WlSurface,
    },
    Connection, QueueHandle,
};
use wayland_protocols::wp::color_management::v1::client::{
    wp_color_management_surface_v1::WpColorManagementSurfaceV1,
    wp_color_manager_v1::{Primaries, RenderIntent, TransferFunction, WpColorManagerV1},
    wp_image_description_v1::{self, WpImageDescriptionV1},
};
use wayland_protocols::wp::cursor_shape::v1::client::{
    wp_cursor_shape_device_v1::{Shape, WpCursorShapeDeviceV1},
    wp_cursor_shape_manager_v1::WpCursorShapeManagerV1,
};
use wayland_protocols::wp::keyboard_shortcuts_inhibit::zv1::client::{
    zwp_keyboard_shortcuts_inhibit_manager_v1::ZwpKeyboardShortcutsInhibitManagerV1,
    zwp_keyboard_shortcuts_inhibitor_v1::ZwpKeyboardShortcutsInhibitorV1,
};
use wayland_protocols::wp::linux_dmabuf::zv1::client::{
    zwp_linux_buffer_params_v1::{Flags, ZwpLinuxBufferParamsV1},
    zwp_linux_dmabuf_v1::ZwpLinuxDmabufV1,
};
use wayland_protocols::wp::pointer_constraints::zv1::client::{
    zwp_locked_pointer_v1::ZwpLockedPointerV1,
    zwp_pointer_constraints_v1::{Lifetime, ZwpPointerConstraintsV1},
};
use wayland_protocols::wp::relative_pointer::zv1::client::{
    zwp_relative_pointer_manager_v1::ZwpRelativePointerManagerV1,
    zwp_relative_pointer_v1::{self, ZwpRelativePointerV1},
};
use wayland_protocols::wp::tablet::zv2::client::{
    zwp_tablet_manager_v2::ZwpTabletManagerV2,
    zwp_tablet_pad_group_v2::{self, ZwpTabletPadGroupV2},
    zwp_tablet_pad_ring_v2::ZwpTabletPadRingV2,
    zwp_tablet_pad_strip_v2::ZwpTabletPadStripV2,
    zwp_tablet_pad_v2::{self, ZwpTabletPadV2},
    zwp_tablet_seat_v2::{self, ZwpTabletSeatV2},
    zwp_tablet_tool_v2::{self, ZwpTabletToolV2},
    zwp_tablet_v2::ZwpTabletV2,
};
use wayland_protocols::wp::viewporter::client::{wp_viewport::WpViewport, wp_viewporter::WpViewporter};

const GHFR_MAGIC: [u8; 4] = *b"GHFR";
const GHFR_VERSION: u16 = 2;
const GH_MSG_HELLO: u16 = 1;
const GH_MSG_RING: u16 = 2;
const GH_MSG_FRAME: u16 = 3;
const GH_MSG_RELEASE: u16 = 4;
const GH_MSG_CURSOR_WANTED: u16 = 6;
const GH_MSG_CURSOR_SHAPE: u16 = 7;
const GH_MSG_CURSOR_MOVE: u16 = 8;

const FOURCC_XR24: u32 = u32::from_le_bytes(*b"XR24");
const DRM_FORMAT_MOD_LINEAR: u64 = 0;
const CICP_TRANSFER_PQ: u8 = 16;

static SHUTDOWN_REQUESTED: AtomicBool = AtomicBool::new(false);

extern "C" fn handle_term_signal(_: std::os::raw::c_int) {
    SHUTDOWN_REQUESTED.store(true, Ordering::Relaxed);
}

#[repr(u8)]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum InputEventType {
    MouseMoveAbs = 1,
    MouseMoveRel = 2,
    MouseButton = 3,
    MouseScroll = 4,
    KeyboardKey = 5,
    DisplayResize = 12,
    DragDropPath = 13,
    ClipboardSync = 14,
    DisplayClose = 15,
    TabletFrame = 16,
}

#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct InputPacket {
    pub event_type: u8,
    pub display_id: u8,
    pub flags: u8,
    pub pad: u8,
    pub code: u16,
    pub pad2: u16,
    pub value: i32,
    pub pad3: i32,
    pub x: f64,
    pub y: f64,
    pub pressure: f64,
    pub tilt_x: f64,
    pub tilt_y: f64,
    pub timestamp_us: u64,
}

const _: () = assert!(std::mem::size_of::<InputPacket>() == 64);

impl InputPacket {
    pub fn as_bytes(&self) -> &[u8] {
        unsafe {
            std::slice::from_raw_parts(
                self as *const Self as *const u8,
                std::mem::size_of::<Self>(),
            )
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum ColourProfile {
    Srgb,
    WideP3,
    HdrPq,
}

pub struct DisplayWindow {
    pub display_id: u32,
    pub window: Window,
    pub viewport: Option<WpViewport>,
    pub color_surface: Option<WpColorManagementSurfaceV1>,
    pub applied_colour: Option<ColourProfile>,
    pub attached_buffer: Option<WlBuffer>,
    pub offset_x: u32,
    pub src_width: u32,
    pub src_height: u32,
    pub width: u32,
    pub height: u32,
    pub configured: bool,
    pub is_resizing: bool,
    pub pending_resize: Option<(u32, u32)>,
    pub expected_frame_size: Option<(u32, u32)>,
    pub resize_sent_at: Option<Instant>,
    pub frame_pending: bool,
    pub last_resize_time: Option<Instant>,
}

pub struct RingState {
    pub generation: u32,
    pub fds: Vec<OwnedFd>,
    pub slot_wl_buffers: HashMap<(u32, u32), (u32, u32, u32, u64, u32, u64, WlBuffer)>,
    pub buffer_to_slot: HashMap<WlBuffer, (u32, u32)>,
    pub busy_refs: HashMap<WlBuffer, usize>,
    pub retired_buffers: HashSet<WlBuffer>,
    pub pending_slot_releases: HashMap<(u32, u32), usize>,
    pub scratch_ids: Vec<u32>,
}

impl Default for RingState {
    fn default() -> Self {
        Self {
            generation: 0,
            fds: Vec::new(),
            slot_wl_buffers: HashMap::new(),
            buffer_to_slot: HashMap::new(),
            busy_refs: HashMap::new(),
            retired_buffers: HashSet::new(),
            pending_slot_releases: HashMap::new(),
            scratch_ids: Vec::with_capacity(64),
        }
    }
}

pub struct ColorState {
    pub manager: Option<WpColorManagerV1>,
    pub srgb_desc: Option<WpImageDescriptionV1>,
    pub srgb_desc_ready: bool,
    pub p3_desc: Option<WpImageDescriptionV1>,
    pub p3_desc_ready: bool,
    pub hdr_pq_desc: Option<WpImageDescriptionV1>,
    pub hdr_pq_desc_ready: bool,
    pub active_profile: ColourProfile,
    pub force_srgb: bool,
}

#[derive(Default)]
pub struct PenState {
    pub manager: Option<ZwpTabletManagerV2>,
    pub seat: Option<ZwpTabletSeatV2>,
    pub active_tool: Option<ZwpTabletToolV2>,
    pub is_eraser: bool,
    pub in_range: bool,
    pub tip_down: bool,
    pub barrel_down: bool,
    pub x: f64,
    pub y: f64,
    pub pressure: f64,
    pub tilt_x: f64,
    pub tilt_y: f64,
    pub dirty: bool,
}

#[derive(Default)]
pub struct ClipboardDndState {
    pub manager: Option<WlDataDeviceManager>,
    pub device: Option<WlDataDevice>,
    pub source: Option<WlDataSource>,
    pub guest_text: Option<String>,
    pub last_guest_text: Option<String>,
    pub current_offer: Option<WlDataOffer>,
    pub offer_mimes: HashMap<WlDataOffer, Vec<String>>,
    pub dnd_pos: (f64, f64),
}

pub struct ViewerApp {
    pub conn: Connection,
    pub run_dir: String,

    pub registry_state: RegistryState,
    pub seat_state: SeatState,
    pub output_state: OutputState,
    pub compositor_state: CompositorState,
    pub xdg_shell_state: XdgShell,
    pub shm_state: Shm,

    pub cursor_surface: WlSurface,
    pub cursor_buffer: Option<WlBuffer>,
    pub cursor_buffer_busy: bool,
    pub cursor_hotspot: (i32, i32),
    pub cursor_visible: bool,
    pub last_pointer_serial: Option<u32>,
    pub last_input_serial: Option<u32>,

    pub is_desktop_mode: bool,
    pub windows: HashMap<u32, DisplayWindow>,
    pub active_display_id: u32,
    pub has_focus: bool,

    pub ring: RingState,
    pub viewporter: Option<WpViewporter>,
    pub dmabuf: Option<ZwpLinuxDmabufV1>,
    pub color: ColorState,

    pub cursor_shape_manager: Option<WpCursorShapeManagerV1>,
    pub cursor_shape_device: Option<WpCursorShapeDeviceV1>,

    pub pen: PenState,

    pub pointer_constraints: Option<ZwpPointerConstraintsV1>,
    pub relative_pointer_manager: Option<ZwpRelativePointerManagerV1>,
    pub pointer: Option<WlPointer>,
    pub keyboard: Option<WlKeyboard>,
    pub locked_pointer: Option<ZwpLockedPointerV1>,
    pub relative_pointer: Option<ZwpRelativePointerV1>,
    pub is_relative_mode: bool,
    pub relative_trigger_button: Option<u32>,

    pub shift_pressed: bool,
    pub alt_pressed: bool,
    pub shortcuts_inhibit_manager: Option<ZwpKeyboardShortcutsInhibitManagerV1>,
    pub shortcuts_inhibitor: Option<ZwpKeyboardShortcutsInhibitorV1>,
    pub seat: Option<WlSeat>,

    pub clip_dnd: ClipboardDndState,

    pub frame_fd: Option<OwnedFd>,
    pub frame_source_registered: bool,

    pub input_stream: Arc<Mutex<Option<fs::File>>>,
    pub input_connecting: Arc<AtomicBool>,
    pub last_input_reconnect: Instant,
    pub focus_stream: Option<UnixStream>,
    pub last_reconnect_attempt: Instant,

    pub running: bool,
    pub qh: QueueHandle<ViewerApp>,
}

fn connect_gh_frame_socket(sock_path: &str) -> std::io::Result<OwnedFd> {
    let fd = socket(
        AddressFamily::Unix,
        SockType::SeqPacket,
        SockFlag::SOCK_CLOEXEC | SockFlag::SOCK_NONBLOCK,
        None,
    )?;
    let addr = UnixAddr::new(sock_path)?;
    connect(fd.as_raw_fd(), &addr)?;
    let mut hello = [0u8; 31];
    hello[0..4].copy_from_slice(&GHFR_MAGIC);
    hello[4..6].copy_from_slice(&GHFR_VERSION.to_le_bytes());
    hello[6..8].copy_from_slice(&GH_MSG_HELLO.to_le_bytes());
    hello[8..12].copy_from_slice(&120_000u32.to_le_bytes());
    hello[12..16].copy_from_slice(&400u32.to_le_bytes());
    hello[16..18].copy_from_slice(&1u16.to_le_bytes());
    hello[18..22].copy_from_slice(&FOURCC_XR24.to_le_bytes());
    hello[22..30].copy_from_slice(&DRM_FORMAT_MOD_LINEAR.to_le_bytes());
    hello[30] = 0;
    let iov_hello = [IoSlice::new(&hello)];

    sendmsg::<()>(fd.as_raw_fd(), &iov_hello, &[], MsgFlags::MSG_NOSIGNAL, None)?;

    let mut wanted = [0u8; 8];
    wanted[0..4].copy_from_slice(&GHFR_MAGIC);
    wanted[4..6].copy_from_slice(&GHFR_VERSION.to_le_bytes());
    wanted[6..8].copy_from_slice(&GH_MSG_CURSOR_WANTED.to_le_bytes());
    let iov_wanted = [IoSlice::new(&wanted)];
    sendmsg::<()>(fd.as_raw_fd(), &iov_wanted, &[], MsgFlags::MSG_NOSIGNAL, None)?;

    Ok(fd)
}

fn try_open_guest_vsock_input() -> Option<fs::File> {
    let fd = socket(AddressFamily::Vsock, SockType::Stream, SockFlag::SOCK_CLOEXEC, None).ok()?;
    let _ = setsockopt(&fd, SendTimeout, &TimeVal::new(0, 50_000));
    let cid = std::env::var("SYMBIONT_VSOCK_CID")
        .ok()
        .and_then(|v| v.parse::<u32>().ok())
        .unwrap_or(3);
    let port = std::env::var("SYMBIONT_VSOCK_INPUT_PORT")
        .ok()
        .and_then(|v| v.parse::<u32>().ok())
        .unwrap_or(5001);
    let addr = VsockAddr::new(cid, port);
    match connect(fd.as_raw_fd(), &addr) {
        Ok(_) => Some(fs::File::from(fd)),
        Err(_) => None,
    }
}

fn send_gh_release(fd: RawFd, generation: u32, slot: u32) {
    let mut pkt = [0u8; 16];
    pkt[0..4].copy_from_slice(&GHFR_MAGIC);
    pkt[4..6].copy_from_slice(&GHFR_VERSION.to_le_bytes());
    pkt[6..8].copy_from_slice(&GH_MSG_RELEASE.to_le_bytes());
    pkt[8..12].copy_from_slice(&generation.to_le_bytes());
    pkt[12..16].copy_from_slice(&slot.to_le_bytes());
    let iov = [IoSlice::new(&pkt)];
    let _ = sendmsg::<()>(fd, &iov, &[], MsgFlags::MSG_NOSIGNAL, None);
}

fn url_decode(input: &str) -> String {
    let mut result = Vec::new();
    let bytes = input.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            if let Ok(byte) =
                u8::from_str_radix(std::str::from_utf8(&bytes[i + 1..i + 3]).unwrap_or(""), 16)
            {
                result.push(byte);
                i += 3;
                continue;
            }
        }
        result.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&result).into_owned()
}

fn base64_decode(input: &str) -> Option<Vec<u8>> {
    fn val(b: u8) -> Option<u8> {
        match b {
            b'A'..=b'Z' => Some(b - b'A'),
            b'a'..=b'z' => Some(b - b'a' + 26),
            b'0'..=b'9' => Some(b - b'0' + 52),
            b'+' => Some(62),
            b'/' => Some(63),
            _ => None,
        }
    }
    let clean: Vec<u8> = input.bytes().filter(|b| !b.is_ascii_whitespace()).collect();
    if clean.len() % 4 != 0 {
        return None;
    }
    let mut out = Vec::with_capacity((clean.len() / 4) * 3);
    for chunk in clean.chunks(4) {
        let a = val(chunk[0])?;
        let b = val(chunk[1])?;
        out.push((a << 2) | (b >> 4));
        if chunk[2] != b'=' {
            let c = val(chunk[2])?;
            out.push(((b & 0x0f) << 4) | (c >> 2));
            if chunk[3] != b'=' {
                let d = val(chunk[3])?;
                out.push(((c & 0x03) << 6) | d);
            }
        }
    }
    Some(out)
}

fn translate_host_to_guest_path(uri: &str) -> Option<String> {
    let clean = uri.trim();
    let host_path = url_decode(clean.strip_prefix("file://")?);
    if !host_path.starts_with('/')
        || host_path.contains('\0')
        || host_path.contains('\\')
        || host_path.split('/').any(|seg| seg == "..")
    {
        return None;
    }
    let mappings = [
        ("/nitro/creative_projects", "Z:"),
        ("/nitro/render_cache", "Y:"),
        ("/nitro/adobe_scratch", "X:"),
        ("/nitro/win_apps", "W:"),
        ("/pool/creative_assets", "V:"),
        ("/nitro/win_appdata_static", "U:"),
    ];
    for (prefix, drive) in mappings {
        let Some(sub) = host_path.strip_prefix(prefix) else {
            continue;
        };
        if sub.is_empty() || sub.starts_with('/') {
            return Some(format!("{}{}", drive, sub.replace('/', "\\")));
        }
    }
    None
}

impl CompositorHandler for ViewerApp {
    fn scale_factor_changed(&mut self, _: &Connection, _: &QueueHandle<Self>, _: &WlSurface, _: i32) {}

    fn frame(&mut self, _: &Connection, _: &QueueHandle<Self>, surface: &WlSurface, _: u32) {
        if let Some(dw) = self.windows.values_mut().find(|dw| dw.window.wl_surface() == surface) {
            dw.frame_pending = false;
        }
    }

    fn transform_changed(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        _: &WlSurface,
        _: wayland_client::protocol::wl_output::Transform,
    ) {
    }

}

impl OutputHandler for ViewerApp {
    fn output_state(&mut self) -> &mut OutputState {
        &mut self.output_state
    }
    fn new_output(&mut self, _: &Connection, _: &QueueHandle<Self>, _: WlOutput) {}
    fn update_output(&mut self, _: &Connection, _: &QueueHandle<Self>, _: WlOutput) {}
    fn output_destroyed(&mut self, _: &Connection, _: &QueueHandle<Self>, _: WlOutput) {}
}

impl WindowHandler for ViewerApp {
    fn request_close(&mut self, _: &Connection, _: &QueueHandle<Self>, window: &Window) {
        if let Some(inhibitor) = self.shortcuts_inhibitor.take() {
            inhibitor.destroy();
        }
        if self.is_desktop_mode {
            self.send_input(InputEventType::DisplayClose, 0, 0, 0.0, 0.0);
            self.running = false;
        } else if let Some((&id, _)) = self.windows.iter().find(|(_, dw)| &dw.window == window) {
            self.send_input(InputEventType::DisplayClose, id as u16, 0, 0.0, 0.0);
        }
    }

    fn configure(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        window: &Window,
        configure: WindowConfigure,
        _: u32,
    ) {
        let resizing = configure.is_resizing();
        let mut newly_configured = false;
        for dw in self.windows.values_mut() {
            if &dw.window == window {
                let was_resizing = dw.is_resizing;
                dw.is_resizing = resizing;
                if !dw.configured {
                    dw.configured = true;
                    newly_configured = true;
                }
                if let (Some(w), Some(h)) = configure.new_size {
                    let new_w = w.get();
                    let new_h = h.get();
                    if dw.width != new_w || dw.height != new_h {
                        dw.width = new_w;
                        dw.height = new_h;
                        if let Some(ref vp) = dw.viewport {
                            vp.set_destination(new_w as i32, new_h as i32);
                            if dw.attached_buffer.is_some() {
                                dw.window.wl_surface().commit();
                            }
                        }
                        dw.pending_resize = Some((new_w, new_h));
                        dw.last_resize_time = Some(Instant::now());
                    }
                }
                if was_resizing && !resizing && dw.pending_resize.is_some() {
                    dw.last_resize_time = Instant::now().checked_sub(Duration::from_millis(250));
                }
                break;
            }
        }
        if newly_configured {
            self.apply_colour_profile_to_windows();
        }
    }
}

impl SeatHandler for ViewerApp {
    fn seat_state(&mut self) -> &mut SeatState {
        &mut self.seat_state
    }
    fn new_seat(&mut self, _: &Connection, qh: &QueueHandle<Self>, seat: WlSeat) {
        self.attach_seat(&seat, qh);
    }
    fn new_capability(
        &mut self,
        _: &Connection,
        qh: &QueueHandle<Self>,
        seat: WlSeat,
        capability: Capability,
    ) {
        self.attach_seat(&seat, qh);
        if capability == Capability::Pointer {
            if let Ok(ptr) = self.seat_state.get_pointer(qh, &seat) {
                if let Some(ref csm) = self.cursor_shape_manager {
                    self.cursor_shape_device = Some(csm.get_pointer(&ptr, qh, ()));
                }
                self.pointer = Some(ptr);
            }
        }
        if capability == Capability::Keyboard {
            if let Ok(kbd) = self.seat_state.get_keyboard(qh, &seat, None) {
                self.keyboard = Some(kbd);
            }
        }
    }
    fn remove_capability(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        _: WlSeat,
        capability: Capability,
    ) {
        if capability == Capability::Pointer {
            self.disable_relative_mode();
            if let Some(csd) = self.cursor_shape_device.take() {
                csd.destroy();
            }
            self.pointer = None;
        }
        if capability == Capability::Keyboard {
            if let Some(inhibitor) = self.shortcuts_inhibitor.take() {
                inhibitor.destroy();
            }
            self.keyboard = None;
        }
    }
    fn remove_seat(&mut self, _: &Connection, _: &QueueHandle<Self>, _: WlSeat) {
        self.seat = None;
        self.clip_dnd.device = None;
    }
}

impl PointerHandler for ViewerApp {
    fn pointer_frame(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        _: &WlPointer,
        events: &[PointerEvent],
    ) {
        for event in events {
            match event.kind {
                PointerEventKind::Enter { serial, .. } => {
                    self.last_pointer_serial = Some(serial);
                    self.last_input_serial = Some(serial);
                    if self.cursor_buffer.is_some() {
                        if let Some(ref ptr) = self.pointer {
                            if self.cursor_visible {
                                ptr.set_cursor(
                                    serial,
                                    Some(&self.cursor_surface),
                                    self.cursor_hotspot.0,
                                    self.cursor_hotspot.1,
                                );
                            } else {
                                ptr.set_cursor(serial, None, 0, 0);
                            }
                        }
                    } else if let Some(ref csd) = self.cursor_shape_device {
                        let shape = if self.pen.active_tool.is_some() {
                            Shape::Crosshair
                        } else {
                            Shape::Default
                        };
                        csd.set_shape(serial, shape);
                    }
                }
                PointerEventKind::Leave { .. } => {}
                PointerEventKind::Motion { .. } => {
                    self.send_abs_pointer_pos(&event.surface, event.position);
                }
                PointerEventKind::Press { serial, button, .. } => {
                    self.focus_surface(&event.surface);
                    self.last_input_serial = Some(serial);
                    self.notify_focus(true);
                    self.send_abs_pointer_pos(&event.surface, event.position);
                    if (button == 0x112 || (button == 0x111 && self.alt_pressed)) && !self.is_relative_mode {
                        self.relative_trigger_button = Some(button);
                        self.enable_relative_mode();
                    }
                    self.send_input(InputEventType::MouseButton, button as u16, 1, 0.0, 0.0);
                }
                PointerEventKind::Release { serial, button, .. } => {
                    self.last_input_serial = Some(serial);
                    if self.is_relative_mode && self.relative_trigger_button == Some(button) {
                        self.disable_relative_mode();
                    }
                    self.send_input(InputEventType::MouseButton, button as u16, 0, 0.0, 0.0);
                }
                PointerEventKind::Axis {
                    horizontal,
                    vertical,
                    ..
                } => {
                    let dx = if horizontal.discrete != 0 {
                        horizontal.discrete as f64 * 120.0
                    } else {
                        horizontal.absolute * 8.0
                    };
                    let dy = if vertical.discrete != 0 {
                        vertical.discrete as f64 * 120.0
                    } else {
                        vertical.absolute * 8.0
                    };
                    if dx != 0.0 || dy != 0.0 {
                        let target_id = self
                            .windows
                            .values()
                            .find(|dw| dw.window.wl_surface() == &event.surface)
                            .map(|dw| dw.display_id as u8)
                            .unwrap_or(self.active_display_id as u8);
                        let packet = InputPacket {
                            event_type: InputEventType::MouseScroll as u8,
                            display_id: target_id,
                            x: dx,
                            y: dy,
                            ..Default::default()
                        };
                        self.send_packet(&packet);
                    }
                }
            }
        }
    }
}

impl KeyboardHandler for ViewerApp {
    fn enter(
        &mut self,
        _: &Connection,
        qh: &QueueHandle<Self>,
        _: &WlKeyboard,
        surface: &WlSurface,
        serial: u32,
        _: &[u32],
        _: &[Keysym],
    ) {
        self.last_input_serial = Some(serial);
        self.focus_surface(surface);
        self.notify_focus(true);

        if let Some(old_inhibitor) = self.shortcuts_inhibitor.take() {
            old_inhibitor.destroy();
        }
        if let (Some(ref mgr), Some(ref seat)) = (&self.shortcuts_inhibit_manager, &self.seat) {
            self.shortcuts_inhibitor = Some(mgr.inhibit_shortcuts(surface, seat, qh, ()));
        }
    }

    fn leave(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        _: &WlKeyboard,
        _: &WlSurface,
        _: u32,
    ) {
        self.alt_pressed = false;
        self.shift_pressed = false;

        for key in [29u16, 97, 42, 54, 56, 100] {
            self.send_input(InputEventType::KeyboardKey, key, 0, 0.0, 0.0);
        }
        if self.is_relative_mode {
            self.disable_relative_mode();
        }
        if let Some(inhibitor) = self.shortcuts_inhibitor.take() {
            inhibitor.destroy();
        }
        self.notify_focus(false);
    }

    fn press_key(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        _: &WlKeyboard,
        serial: u32,
        event: KeyEvent,
    ) {
        self.last_input_serial = Some(serial);
        if event.raw_code == 42 || event.raw_code == 54 {
            self.shift_pressed = true;
        }
        if event.raw_code == 56 || event.raw_code == 100 {
            self.alt_pressed = true;
        }
        if self.shift_pressed && self.alt_pressed && event.raw_code == 16 {
            self.disable_relative_mode();
            if let Some(inhibitor) = self.shortcuts_inhibitor.take() {
                inhibitor.destroy();
            }
            self.notify_focus(false);
            return;
        }
        self.send_input(InputEventType::KeyboardKey, event.raw_code as u16, 1, 0.0, 0.0);
    }

    fn release_key(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        _: &WlKeyboard,
        serial: u32,
        event: KeyEvent,
    ) {
        self.last_input_serial = Some(serial);
        if event.raw_code == 42 || event.raw_code == 54 {
            self.shift_pressed = false;
        }
        if event.raw_code == 56 || event.raw_code == 100 {
            self.alt_pressed = false;
            if self.is_relative_mode {
                self.disable_relative_mode();
            }
        }
        self.send_input(InputEventType::KeyboardKey, event.raw_code as u16, 0, 0.0, 0.0);
    }

    fn update_modifiers(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        _: &WlKeyboard,
        _: u32,
        _: Modifiers,
    ) {
    }
}

impl wayland_client::Dispatch<WpImageDescriptionV1, ()> for ViewerApp {
    fn event(
        state: &mut Self,
        img_desc: &WpImageDescriptionV1,
        event: wp_image_description_v1::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        if let wp_image_description_v1::Event::Ready { .. } = event {
            if state.color.srgb_desc.as_ref() == Some(img_desc) {
                state.color.srgb_desc_ready = true;
            }
            if state.color.p3_desc.as_ref() == Some(img_desc) {
                state.color.p3_desc_ready = true;
            }
            if state.color.hdr_pq_desc.as_ref() == Some(img_desc) {
                state.color.hdr_pq_desc_ready = true;
            }
            state.apply_colour_profile_to_windows();
        }
    }
}

impl wayland_client::Dispatch<ZwpTabletSeatV2, ()> for ViewerApp {
    fn event(
        _: &mut Self,
        _: &ZwpTabletSeatV2,
        _: zwp_tablet_seat_v2::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
    }

    wayland_client::event_created_child!(ViewerApp, ZwpTabletSeatV2, [
        zwp_tablet_seat_v2::EVT_TABLET_ADDED_OPCODE => (ZwpTabletV2, ()),
        zwp_tablet_seat_v2::EVT_TOOL_ADDED_OPCODE => (ZwpTabletToolV2, ()),
        zwp_tablet_seat_v2::EVT_PAD_ADDED_OPCODE => (ZwpTabletPadV2, ()),
    ]);
}

impl wayland_client::Dispatch<ZwpTabletPadV2, ()> for ViewerApp {
    fn event(
        _: &mut Self,
        _: &ZwpTabletPadV2,
        _: zwp_tablet_pad_v2::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
    }

    wayland_client::event_created_child!(ViewerApp, ZwpTabletPadV2, [
        zwp_tablet_pad_v2::EVT_GROUP_OPCODE => (ZwpTabletPadGroupV2, ()),
    ]);
}

impl wayland_client::Dispatch<ZwpTabletPadGroupV2, ()> for ViewerApp {
    fn event(
        _: &mut Self,
        _: &ZwpTabletPadGroupV2,
        _: zwp_tablet_pad_group_v2::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
    }

    wayland_client::event_created_child!(ViewerApp, ZwpTabletPadGroupV2, [
        zwp_tablet_pad_group_v2::EVT_RING_OPCODE => (ZwpTabletPadRingV2, ()),
        zwp_tablet_pad_group_v2::EVT_STRIP_OPCODE => (ZwpTabletPadStripV2, ()),
    ]);
}

impl wayland_client::Dispatch<ZwpTabletToolV2, ()> for ViewerApp {
    fn event(
        state: &mut Self,
        tool: &ZwpTabletToolV2,
        event: zwp_tablet_tool_v2::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        match event {
            zwp_tablet_tool_v2::Event::Type { tool_type } => {
                state.pen.is_eraser =
                    tool_type == wayland_client::WEnum::Value(zwp_tablet_tool_v2::Type::Eraser);
                state.pen.dirty = true;
            }
            zwp_tablet_tool_v2::Event::ProximityIn { serial, surface, .. } => {
                state.last_input_serial = Some(serial);
                state.focus_surface(&surface);
                state.notify_focus(true);
                state.pen.active_tool = Some(tool.clone());
                state.pen.in_range = true;
                state.pen.dirty = true;
            }
            zwp_tablet_tool_v2::Event::ProximityOut => {
                state.pen.in_range = false;
                state.pen.tip_down = false;
                state.pen.barrel_down = false;
                state.pen.pressure = 0.0;
                state.pen.active_tool = None;
                state.flush_tablet_frame();
            }
            zwp_tablet_tool_v2::Event::Down { serial } => {
                state.last_input_serial = Some(serial);
                state.pen.tip_down = true;
                state.pen.dirty = true;
            }
            zwp_tablet_tool_v2::Event::Up => {
                state.pen.tip_down = false;
                state.pen.pressure = 0.0;
                state.pen.dirty = true;
            }
            zwp_tablet_tool_v2::Event::Motion { x, y } => {
                let (win_w, win_h) = state.active_window_size();
                if win_w > 0 && win_h > 0 {
                    state.pen.x = x / win_w as f64;
                    state.pen.y = y / win_h as f64;
                    state.pen.dirty = true;
                }
            }
            zwp_tablet_tool_v2::Event::Pressure { pressure } => {
                state.pen.pressure = pressure as f64 / 65535.0;
                state.pen.dirty = true;
            }
            zwp_tablet_tool_v2::Event::Tilt { tilt_x, tilt_y } => {
                state.pen.tilt_x = tilt_x;
                state.pen.tilt_y = tilt_y;
                state.pen.dirty = true;
            }
            zwp_tablet_tool_v2::Event::Button {
                state: btn_state, ..
            } => {
                state.pen.barrel_down = btn_state
                    == wayland_client::WEnum::Value(zwp_tablet_tool_v2::ButtonState::Pressed);
                state.pen.dirty = true;
            }
            zwp_tablet_tool_v2::Event::Frame { .. } => {
                if state.pen.dirty {
                    state.flush_tablet_frame();
                }
            }
            _ => {}
        }
    }
}

impl wayland_client::Dispatch<ZwpRelativePointerV1, ()> for ViewerApp {
    fn event(
        state: &mut Self,
        _: &ZwpRelativePointerV1,
        event: zwp_relative_pointer_v1::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        if let zwp_relative_pointer_v1::Event::RelativeMotion { dx, dy, .. } = event {
            if state.is_relative_mode {
                state.send_input(InputEventType::MouseMoveRel, 0, 0, dx, dy);
            }
        }
    }
}

impl wayland_client::Dispatch<WlDataOffer, ()> for ViewerApp {
    fn event(
        state: &mut Self,
        offer: &WlDataOffer,
        event: wayland_client::protocol::wl_data_offer::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        if let wayland_client::protocol::wl_data_offer::Event::Offer { mime_type } = event {
            state
                .clip_dnd
                .offer_mimes
                .entry(offer.clone())
                .or_default()
                .push(mime_type);
        }
    }
}

impl wayland_client::Dispatch<WlDataSource, ()> for ViewerApp {
    fn event(
        state: &mut Self,
        source: &WlDataSource,
        event: wl_data_source::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        match event {
            wl_data_source::Event::Send { fd, .. } => {
                let mut file = std::fs::File::from(fd);
                if let Some(ref text) = state.clip_dnd.guest_text {
                    let _ = file.write_all(text.as_bytes());
                }
            }
            wl_data_source::Event::Cancelled => {
                if state.clip_dnd.source.as_ref() == Some(source) {
                    state.clip_dnd.source = None;
                    state.clip_dnd.last_guest_text = None;
                }
                source.destroy();
            }
            _ => {}
        }
    }
}

impl wayland_client::Dispatch<WlDataDevice, ()> for ViewerApp {
    fn event(
        state: &mut Self,
        _: &WlDataDevice,
        event: wayland_client::protocol::wl_data_device::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        match event {
            wayland_client::protocol::wl_data_device::Event::DataOffer { id } => {
                state.clip_dnd.offer_mimes.entry(id.clone()).or_default().clear();
                state.clip_dnd.current_offer = Some(id);
            }
            wayland_client::protocol::wl_data_device::Event::Enter {
                serial,
                surface,
                x,
                y,
                id,
            } => {
                state.focus_surface(&surface);
                state.clip_dnd.dnd_pos = (x, y);

                if let Some(offer) = id {
                    state.clip_dnd.current_offer = Some(offer.clone());
                    offer.set_actions(DndAction::Copy, DndAction::Copy);
                    offer.accept(serial, Some("text/uri-list".to_string()));
                }
            }
            wayland_client::protocol::wl_data_device::Event::Motion { x, y, .. } => {
                state.clip_dnd.dnd_pos = (x, y);
            }
            wayland_client::protocol::wl_data_device::Event::Drop => {
                if let Some(offer) = state.clip_dnd.current_offer.take() {
                    let mimes = state.clip_dnd.offer_mimes.remove(&offer).unwrap_or_default();
                    if mimes.iter().any(|m| m == "text/uri-list") {
                        if let Ok((read_fd, write_fd)) = nix::unistd::pipe() {
                            offer.receive("text/uri-list".to_string(), write_fd.as_fd());
                            drop(write_fd);
                            let _ = state.conn.flush();

                            let stream_clone = Arc::clone(&state.input_stream);
                            let display_id = state.active_display_id as u8;
                            let (win_w, win_h) = state.active_window_size();
                            let (dnd_x, dnd_y) = state.clip_dnd.dnd_pos;
                            let conn_clone = state.conn.clone();

                            std::thread::spawn(move || {
                                let file = std::fs::File::from(read_fd);
                                let mut content = String::new();
                                if file.take(1_048_575).read_to_string(&mut content).is_ok() {
                                    let norm_x = if win_w > 0 { dnd_x / win_w as f64 } else { 0.0 };
                                    let norm_y = if win_h > 0 { dnd_y / win_h as f64 } else { 0.0 };
                                    for line in content.lines() {
                                        if let Some(win_path) = translate_host_to_guest_path(line) {
                                            let payload = win_path.as_bytes();
                                            let packet = InputPacket {
                                                event_type: InputEventType::DragDropPath as u8,
                                                display_id,
                                                value: payload.len() as i32,
                                                x: norm_x,
                                                y: norm_y,
                                                ..Default::default()
                                            };
                                            if let Ok(mut guard) = stream_clone.lock() {
                                                if let Some(ref mut s) = *guard {
                                                    if s.write_all(packet.as_bytes()).is_err()
                                                        || s.write_all(payload).is_err()
                                                    {
                                                        *guard = None;
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                                offer.finish();
                                offer.destroy();
                                let _ = conn_clone.flush();
                            });
                        } else {
                            offer.destroy();
                        }
                    } else {
                        offer.destroy();
                    }
                }
            }
            wayland_client::protocol::wl_data_device::Event::Leave => {
                if let Some(offer) = state.clip_dnd.current_offer.take() {
                    state.clip_dnd.offer_mimes.remove(&offer);
                    offer.destroy();
                }
            }
            wayland_client::protocol::wl_data_device::Event::Selection { id } => {
                if let Some(offer) = id {
                    let mimes = state.clip_dnd.offer_mimes.remove(&offer).unwrap_or_default();
                    let mime = if mimes.iter().any(|m| m == "text/plain;charset=utf-8") {
                        Some("text/plain;charset=utf-8")
                    } else if mimes.iter().any(|m| m == "text/plain") {
                        Some("text/plain")
                    } else {
                        None
                    };
                    if let Some(mime_str) = mime {
                        if let Ok((read_fd, write_fd)) = nix::unistd::pipe() {
                            offer.receive(mime_str.to_string(), write_fd.as_fd());
                            drop(write_fd);
                            let _ = state.conn.flush();

                            let stream_clone = Arc::clone(&state.input_stream);
                            let display_id = state.active_display_id as u8;
                            let last_guest = state.clip_dnd.last_guest_text.take();
                            let conn_clone = state.conn.clone();

                            std::thread::spawn(move || {
                                let file = std::fs::File::from(read_fd);
                                let mut text = String::new();
                                if file.take(1_048_575).read_to_string(&mut text).is_ok()
                                    && !text.is_empty()
                                    && last_guest.as_deref() != Some(text.as_str())
                                {
                                    let payload = text.as_bytes();
                                    let packet = InputPacket {
                                        event_type: InputEventType::ClipboardSync as u8,
                                        display_id,
                                        value: payload.len() as i32,
                                        ..Default::default()
                                    };
                                    if let Ok(mut guard) = stream_clone.lock() {
                                        if let Some(ref mut s) = *guard {
                                            if s.write_all(packet.as_bytes()).is_err()
                                                || s.write_all(payload).is_err()
                                            {
                                                *guard = None;
                                            }
                                        }
                                    }
                                }
                                offer.destroy();
                                let _ = conn_clone.flush();
                            });
                        } else {
                            offer.destroy();
                        }
                    } else {
                        offer.destroy();
                    }
                }
            }
            _ => {},
        }
    }

    wayland_client::event_created_child!(ViewerApp, WlDataDevice, [
        wl_data_device::EVT_DATA_OFFER_OPCODE => (WlDataOffer, ()),
    ]);
}

delegate_compositor!(ViewerApp);
delegate_output!(ViewerApp);
delegate_xdg_shell!(ViewerApp);
delegate_xdg_window!(ViewerApp);
delegate_seat!(ViewerApp);
delegate_pointer!(ViewerApp);
delegate_keyboard!(ViewerApp);
delegate_registry!(ViewerApp);
delegate_shm!(ViewerApp);

impl ShmHandler for ViewerApp {
    fn shm_state(&mut self) -> &mut Shm {
        &mut self.shm_state
    }
}

impl ProvidesRegistryState for ViewerApp {
    fn registry(&mut self) -> &mut RegistryState {
        &mut self.registry_state
    }

    registry_handlers![OutputState, SeatState];
}

wayland_client::delegate_noop!(ViewerApp: ignore WlShmPool);
wayland_client::delegate_noop!(ViewerApp: ignore ZwpLinuxBufferParamsV1);
wayland_client::delegate_noop!(ViewerApp: ignore ZwpLinuxDmabufV1);
wayland_client::delegate_noop!(ViewerApp: ignore ZwpTabletManagerV2);
wayland_client::delegate_noop!(ViewerApp: ignore ZwpTabletV2);
wayland_client::delegate_noop!(ViewerApp: ignore ZwpTabletPadRingV2);
wayland_client::delegate_noop!(ViewerApp: ignore ZwpTabletPadStripV2);
wayland_client::delegate_noop!(ViewerApp: ignore WpViewporter);
wayland_client::delegate_noop!(ViewerApp: ignore WpViewport);
wayland_client::delegate_noop!(ViewerApp: ignore ZwpPointerConstraintsV1);
wayland_client::delegate_noop!(ViewerApp: ignore ZwpLockedPointerV1);
wayland_client::delegate_noop!(ViewerApp: ignore ZwpRelativePointerManagerV1);
wayland_client::delegate_noop!(ViewerApp: ignore ZwpKeyboardShortcutsInhibitManagerV1);
wayland_client::delegate_noop!(ViewerApp: ignore ZwpKeyboardShortcutsInhibitorV1);
wayland_client::delegate_noop!(ViewerApp: ignore WlDataDeviceManager);
wayland_client::delegate_noop!(ViewerApp: ignore WpCursorShapeManagerV1);
wayland_client::delegate_noop!(ViewerApp: ignore WpCursorShapeDeviceV1);
wayland_client::delegate_noop!(ViewerApp: ignore WpColorManagerV1);
wayland_client::delegate_noop!(ViewerApp: ignore WpColorManagementSurfaceV1);
wayland_client::delegate_noop!(ViewerApp: ignore wayland_protocols::wp::color_management::v1::client::wp_image_description_creator_params_v1::WpImageDescriptionCreatorParamsV1);

impl wayland_client::Dispatch<WlBuffer, ()> for ViewerApp {
    fn event(
        state: &mut Self,
        buffer: &WlBuffer,
        event: wayland_client::protocol::wl_buffer::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        if let wayland_client::protocol::wl_buffer::Event::Release = event {
            if state.cursor_buffer.as_ref() == Some(buffer) {
                state.cursor_buffer_busy = false;
                return;
            }
            for dw in state.windows.values_mut() {
                if dw.attached_buffer.as_ref() == Some(buffer) {
                    dw.attached_buffer = None;
                    dw.frame_pending = false;
                }
            }
            if !state.ring.busy_refs.contains_key(buffer) && state.ring.retired_buffers.remove(buffer)
            {
                state.ring.buffer_to_slot.remove(buffer);
                buffer.destroy();
                return;
            }
            let remaining = if let Some(refs) = state.ring.busy_refs.get_mut(buffer) {
                *refs = refs.saturating_sub(1);
                *refs
            } else {
                0
            };
            if remaining == 0 {
                state.ring.busy_refs.remove(buffer);
                if let Some(&(gen, slot)) = state.ring.buffer_to_slot.get(buffer) {
                    state.release_slot_ref(gen, slot);
                }
                if state.ring.retired_buffers.remove(buffer) {
                    state.ring.buffer_to_slot.remove(buffer);
                    buffer.destroy();
                }
            }
        }
    }
}

impl ViewerApp {
    fn retire_or_destroy_buffer(&mut self, old_buf: WlBuffer) {
        if self.ring.busy_refs.get(&old_buf).copied().unwrap_or(0) > 0 {
            self.ring.retired_buffers.insert(old_buf);
        } else {
            self.ring.buffer_to_slot.remove(&old_buf);
            old_buf.destroy();
        }
    }

    fn apply_colour_profile_to_windows(&mut self) {
        let target = self.color.active_profile;
        let (desc, ready) = match target {
            ColourProfile::Srgb => (&self.color.srgb_desc, self.color.srgb_desc_ready),
            ColourProfile::WideP3 => (&self.color.p3_desc, self.color.p3_desc_ready),
            ColourProfile::HdrPq => (&self.color.hdr_pq_desc, self.color.hdr_pq_desc_ready),
        };
        let (Some(img_desc), true) = (desc, ready) else {
            return;
        };
        for dw in self.windows.values_mut() {
            if dw.configured && dw.applied_colour != Some(target) {
                if let Some(ref cs) = dw.color_surface {
                    cs.set_image_description(img_desc, RenderIntent::Perceptual);
                    dw.applied_colour = Some(target);
                    if dw.attached_buffer.is_some() {
                        dw.window.wl_surface().commit();
                    }
                }
            }
        }
    }

    fn release_slot_ref(&mut self, generation: u32, slot: u32) {
        if let Some(count) = self.ring.pending_slot_releases.get_mut(&(generation, slot)) {
            if *count > 1 {
                *count -= 1;
            } else {
                self.ring.pending_slot_releases.remove(&(generation, slot));
                if let Some(ref fd) = self.frame_fd {
                    send_gh_release(fd.as_raw_fd(), generation, slot);
                }
            }
        }
    }

    fn active_window_size(&self) -> (u32, u32) {
        self.windows
            .get(&self.active_display_id)
            .map(|dw| (dw.width, dw.height))
            .unwrap_or((1920, 1080))
    }

    fn focus_surface(&mut self, surface: &WlSurface) {
        if let Some(dw) = self
            .windows
            .values()
            .find(|dw| dw.window.wl_surface() == surface)
        {
            self.active_display_id = dw.display_id;
        }
    }

    fn recalculate_window_offsets(&mut self) {
        self.ring.scratch_ids.clear();
        self.ring.scratch_ids.extend(self.windows.keys().copied());
        self.ring.scratch_ids.sort_unstable();
        let mut cur_x = 0u32;
        for i in 0..self.ring.scratch_ids.len() {
            let id = self.ring.scratch_ids[i];
            if let Some(dw) = self.windows.get_mut(&id) {
                dw.offset_x = cur_x;
                cur_x += dw.src_width;
            }
        }
    }

    fn sync_source_geometry_on_frame(&mut self, frame_w: u32, frame_h: u32) {
        if self.is_desktop_mode {
            return;
        }
        let has_expected = self
            .windows
            .values()
            .any(|dw| dw.expected_frame_size.is_some());
        if !has_expected {
            return;
        }
        let mut expected_total_w = 0u32;
        let mut expected_max_h = 0u32;
        let mut timed_out = false;
        for dw in self.windows.values() {
            let (w, h) = dw
                .expected_frame_size
                .unwrap_or((dw.src_width, dw.src_height));
            expected_total_w = expected_total_w.saturating_add(w);
            expected_max_h = expected_max_h.max(h);
            if let Some(sent_at) = dw.resize_sent_at {
                if sent_at.elapsed() >= Duration::from_millis(1500) {
                    timed_out = true;
                }
            }
        }
        let aligned_expected_w = (expected_total_w & !3).max(640);
        let aligned_expected_h = (expected_max_h & !3).max(480);
        if (frame_w == aligned_expected_w && frame_h == aligned_expected_h) || timed_out {
            for dw in self.windows.values_mut() {
                if let Some((ew, eh)) = dw.expected_frame_size.take() {
                    dw.src_width = ew;
                    dw.src_height = eh;
                }
                dw.resize_sent_at = None;
            }
            self.recalculate_window_offsets();
        }
    }

    pub fn close_display_window(&mut self, id: u32) {
        if self.active_display_id == id || self.windows.is_empty() {
            self.disable_relative_mode();
        }
        if let Some(mut dw) = self.windows.remove(&id) {
            let stale_keys: Vec<(u32, u32)> = self
                .ring
                .slot_wl_buffers
                .keys()
                .copied()
                .filter(|&(_, did)| did == id)
                .collect();
            for key in stale_keys {
                if let Some((_, _, _, _, _, _, old_buf)) = self.ring.slot_wl_buffers.remove(&key) {
                    self.retire_or_destroy_buffer(old_buf);
                }
            }
            if let Some(vp) = dw.viewport.take() {
                vp.destroy();
            }
            if let Some(cs) = dw.color_surface.take() {
                cs.destroy();
            }
        }
        self.recalculate_window_offsets();
        if self.windows.is_empty() {
            self.running = false;
        } else if self.active_display_id == id {
            if let Some(&next_id) = self.windows.keys().min() {
                self.active_display_id = next_id;
            }
        }
    }

    pub fn notify_focus(&mut self, focused: bool) {
        if self.has_focus == focused {
            return;
        }
        self.has_focus = focused;
        if self.focus_stream.is_none() {
            self.focus_stream = UnixStream::connect(format!("{}/focus.sock", self.run_dir)).ok();
        }
        if let Some(ref mut s) = self.focus_stream {
            let msg = if focused {
                b"FOCUS_IN\n".as_slice()
            } else {
                b"FOCUS_OUT\n".as_slice()
            };
            if s.write_all(msg).is_err() {
                self.focus_stream = None;
            }
        }
    }

    pub fn attach_seat(&mut self, seat: &WlSeat, qh: &QueueHandle<Self>) {
        if self.seat.is_none() {
            if let Some(ref ddm) = self.clip_dnd.manager {
                self.clip_dnd.device = Some(ddm.get_data_device(seat, qh, ()));
            }
            self.seat = Some(seat.clone());
        }
        if self.pen.seat.is_none() {
            if let Some(ref mgr) = self.pen.manager {
                self.pen.seat = Some(mgr.get_tablet_seat(seat, qh, ()));
            }
        }
    }

    pub fn create_display_window(
        &mut self,
        display_id: u32,
        width: u32,
        height: u32,
        custom_app_id: Option<String>,
        custom_title: Option<String>,
    ) {
        if let Some(existing) = self.windows.get_mut(&display_id) {
            existing.width = width;
            existing.height = height;
            existing.src_width = width;
            existing.src_height = height;
            existing.expected_frame_size = None;
            existing.resize_sent_at = None;
            if let Some(t) = custom_title {
                existing.window.set_title(t);
            }
            if let Some(aid) = custom_app_id {
                existing.window.set_app_id(aid);
            }
            self.recalculate_window_offsets();
            return;
        }

        let surface = self.compositor_state.create_surface(&self.qh);
        let (decorations, default_title, default_app_id) = if self.is_desktop_mode {
            (
                WindowDecorations::ServerDefault,
                "Symbiont Windows 11 Desktop (Admin)".to_string(),
                "symbiont-desktop".to_string(),
            )
        } else {
            match display_id {
                1 => (
                    WindowDecorations::None,
                    "Adobe Photoshop (Symbiont)".to_string(),
                    "adobe-photoshop".to_string(),
                ),
                2 => (
                    WindowDecorations::None,
                    "Adobe Illustrator (Symbiont)".to_string(),
                    "adobe-illustrator".to_string(),
                ),
                3 => (
                    WindowDecorations::None,
                    "Adobe InDesign (Symbiont)".to_string(),
                    "adobe-indesign".to_string(),
                ),
                _ => (
                    WindowDecorations::None,
                    format!("Symbiont Container (Display {})", display_id),
                    format!("symbiont-display-{}", display_id),
                ),
            }
        };

        let title = custom_title.unwrap_or(default_title);
        let app_id = custom_app_id.unwrap_or(default_app_id);

        let window = self
            .xdg_shell_state
            .create_window(surface, decorations, &self.qh);
        window.set_title(title);
        window.set_app_id(app_id);
        window.commit();

        let viewport = self
            .viewporter
            .as_ref()
            .map(|vp| vp.get_viewport(window.wl_surface(), &self.qh, ()));

        let color_surface = self
            .color
            .manager
            .as_ref()
            .map(|cm| cm.get_surface(window.wl_surface(), &self.qh, ()));

        let dw = DisplayWindow {
            display_id,
            window,
            viewport,
            color_surface,
            applied_colour: None,
            attached_buffer: None,
            offset_x: 0,
            src_width: width,
            src_height: height,
            width,
            height,
            configured: false,
            is_resizing: false,
            pending_resize: None,
            expected_frame_size: None,
            resize_sent_at: None,
            last_resize_time: None,
            frame_pending: false,
        };

        self.windows.insert(display_id, dw);
        self.recalculate_window_offsets();
        self.active_display_id = display_id;
    }

    pub fn enable_relative_mode(&mut self) {
        if self.is_relative_mode {
            return;
        }
        let qh = self.qh.clone();
        let active_surface = self
            .windows
            .get(&self.active_display_id)
            .map(|dw| dw.window.wl_surface().clone());

        if let (Some(surface), Some(ref constraints), Some(ref pointer), Some(ref rel_mgr)) = (
            active_surface,
            &self.pointer_constraints,
            &self.pointer,
            &self.relative_pointer_manager,
        ) {
            let locked =
                constraints.lock_pointer(&surface, pointer, None, Lifetime::Persistent, &qh, ());
            let relative = rel_mgr.get_relative_pointer(pointer, &qh, ());
            self.locked_pointer = Some(locked);
            self.relative_pointer = Some(relative);
            self.is_relative_mode = true;
        }
    }

    pub fn disable_relative_mode(&mut self) {
        if !self.is_relative_mode {
            return;
        }
        if let Some(locked) = self.locked_pointer.take() {
            locked.destroy();
        }
        if let Some(rel) = self.relative_pointer.take() {
            rel.destroy();
        }
        self.is_relative_mode = false;
        self.relative_trigger_button = None;
    }

    fn ensure_input_stream(&mut self) {
        let needs_connect = self
            .input_stream
            .try_lock()
            .map(|g| g.is_none())
            .unwrap_or(false);
        if needs_connect
            && !self.input_connecting.load(Ordering::Acquire)
            && self.last_input_reconnect.elapsed() >= Duration::from_millis(500)
        {
            self.last_input_reconnect = Instant::now();
            self.input_connecting.store(true, Ordering::Release);
            let stream_arc = Arc::clone(&self.input_stream);
            let flag = Arc::clone(&self.input_connecting);
            std::thread::spawn(move || {
                if let Some(file) = try_open_guest_vsock_input() {
                    if let Ok(mut guard) = stream_arc.lock() {
                        *guard = Some(file);
                    }
                }
                flag.store(false, Ordering::Release);
            });
        }
    }

    fn send_packet(&mut self, packet: &InputPacket) {
        self.ensure_input_stream();
        if let Ok(mut guard) = self.input_stream.try_lock() {
            if let Some(ref mut stream) = *guard {
                if stream.write_all(packet.as_bytes()).is_err() {
                    *guard = None;
                }
            }
        }
    }

    fn send_input(&mut self, event_type: InputEventType, code: u16, val: i32, x: f64, y: f64) {
        let packet = InputPacket {
            event_type: event_type as u8,
            display_id: self.active_display_id as u8,
            code,
            value: val,
            x,
            y,
            ..Default::default()
        };
        self.send_packet(&packet);
    }

    fn send_abs_pointer_pos(&mut self, surface: &WlSurface, position: (f64, f64)) {
        if !self.is_relative_mode {
            let (target_id, win_w, win_h) = self
                .windows
                .values()
                .find(|dw| dw.window.wl_surface() == surface)
                .map(|dw| (dw.display_id as u8, dw.width, dw.height))
                .unwrap_or_else(|| {
                    let (w, h) = self.active_window_size();
                    (self.active_display_id as u8, w, h)
                });
            if win_w > 0 && win_h > 0 {
                let norm_x = (position.0 / win_w as f64).clamp(0.0, 1.0);
                let norm_y = (position.1 / win_h as f64).clamp(0.0, 1.0);
                let packet = InputPacket {
                    event_type: InputEventType::MouseMoveAbs as u8,
                    display_id: target_id,
                    x: norm_x,
                    y: norm_y,
                    ..Default::default()
                };
                self.send_packet(&packet);
            }
        }
    }

    fn flush_tablet_frame(&mut self) {
        let mut flags = 0u8;
        if self.pen.in_range {
            flags |= 0x01;
        }
        if self.pen.is_eraser {
            flags |= 0x02;
        }
        if self.pen.tip_down {
            flags |= 0x04;
        }
        if self.pen.barrel_down {
            flags |= 0x08;
        }

        let packet = InputPacket {
            event_type: InputEventType::TabletFrame as u8,
            display_id: self.active_display_id as u8,
            flags,
            value: if self.pen.in_range { 1 } else { 0 },
            x: self.pen.x,
            y: self.pen.y,
            pressure: self.pen.pressure,
            tilt_x: self.pen.tilt_x,
            tilt_y: self.pen.tilt_y,
            ..Default::default()
        };
        self.send_packet(&packet);
        self.pen.dirty = false;
    }

    pub fn send_resize_command(&mut self, display_id: u32, width: u32, height: u32) {
        let packet = InputPacket {
            event_type: InputEventType::DisplayResize as u8,
            display_id: display_id as u8,
            code: display_id as u16,
            x: width as f64,
            y: height as f64,
            ..Default::default()
        };
        self.send_packet(&packet);
    }

    pub fn handle_control_client(&mut self, mut stream: UnixStream) {
        let _ = stream.set_nonblocking(false);
        let _ = stream.set_read_timeout(Some(Duration::from_millis(50)));
        let mut buf = Vec::new();
        let mut chunk = [0u8; 8192];
        loop {
            match stream.read(&mut chunk) {
                Ok(0) => break,
                Ok(n) => {
                    buf.extend_from_slice(&chunk[..n]);
                    if buf.len() >= 1_048_576 {
                        break;
                    }
                }
                Err(e) if e.kind() == ErrorKind::WouldBlock || e.kind() == ErrorKind::TimedOut => break,
                Err(_) => return,
            }
        }
        let text = String::from_utf8_lossy(&buf);
        for raw_line in text.lines() {
            let trimmed = raw_line.trim();
            if trimmed.is_empty() {
                continue;
            }
            let parts: Vec<&str> = trimmed.split_whitespace().collect();
            if parts.len() >= 4 && parts[0] == "OPEN_HEAD" && !self.is_desktop_mode {
                if let (Ok(id), Ok(w), Ok(h)) = (
                    parts[1].parse::<u32>(),
                    parts[2].parse::<u32>(),
                    parts[3].parse::<u32>(),
                ) {
                    let custom_app_id = parts
                        .get(4)
                        .filter(|s| !s.is_empty())
                        .map(|s| s.to_string());
                    let custom_title = if parts.len() > 5 {
                        Some(parts[5..].join(" "))
                    } else {
                        None
                    };
                    self.create_display_window(id, w, h, custom_app_id, custom_title);
                }
            } else if parts.len() >= 2 && parts[0] == "CLOSE_HEAD" && !self.is_desktop_mode {
                if let Ok(id) = parts[1].parse::<u32>() {
                    self.close_display_window(id);
                }
            } else if parts.len() >= 2 && parts[0] == "CLIPBOARD_SET" {
                if let Some(decoded) = base64_decode(parts[1]) {
                    if let Ok(clip_text) = String::from_utf8(decoded) {
                        self.clip_dnd.guest_text = Some(clip_text.clone());
                        self.clip_dnd.last_guest_text = Some(clip_text);
                        if let (Some(ref ddm), Some(ref dd), Some(serial)) = (
                            &self.clip_dnd.manager,
                            &self.clip_dnd.device,
                            self.last_input_serial,
                        ) {
                            if let Some(old_src) = self.clip_dnd.source.take() {
                                old_src.destroy();
                            }
                            let src = ddm.create_data_source(&self.qh, ());
                            src.offer("text/plain;charset=utf-8".to_string());
                            src.offer("text/plain".to_string());
                            dd.set_selection(Some(&src), serial);
                            self.clip_dnd.source = Some(src);
                        }
                    }
                }
            }
        }
    }

    pub fn try_recv_gh_packet(&mut self) -> Option<()> {
        let raw_fd = self.frame_fd.as_ref()?.as_raw_fd();
        let mut buf = [0u8; 2048];
        let (msg_bytes, mut recv_fds) = {
            let mut iov = [IoSliceMut::new(&mut buf)];
            let mut cmsg = nix::cmsg_space!([RawFd; 16]);
            let msg = match recvmsg::<()>(raw_fd, &mut iov, Some(&mut cmsg), MsgFlags::MSG_CMSG_CLOEXEC) {
                Ok(m) => m,
                Err(nix::errno::Errno::EAGAIN) => return None,
                Err(_) => {
                    self.frame_fd = None;
                    self.frame_source_registered = false;
                    return None;
                }
            };
            let mut fds = Vec::new();
            if let Ok(cmsgs) = msg.cmsgs() {
                for cmsg in cmsgs {
                    if let ControlMessageOwned::ScmRights(raw_fds) = cmsg {
                        for fd in raw_fds {
                            fds.push(unsafe { OwnedFd::from_raw_fd(fd) });
                        }
                    }
                }
            }
            (msg.bytes, fds)
        };
        if msg_bytes == 0 {
            self.frame_fd = None;
            self.frame_source_registered = false;
            return None;
        }
        if msg_bytes < 8 || buf[0..4] != GHFR_MAGIC {
            return Some(());
        }
        let version = u16::from_le_bytes([buf[4], buf[5]]);
        let kind = u16::from_le_bytes([buf[6], buf[7]]);
        if version != GHFR_VERSION {
            return Some(());
        }

        match kind {
            GH_MSG_RING if msg_bytes >= 24 => {
                let generation = u32::from_le_bytes(buf[8..12].try_into().ok()?);
                let _slots = u32::from_le_bytes(buf[12..16].try_into().ok()?);
                let fds = recv_fds;
                self.ring.generation = generation;
                self.ring
                    .pending_slot_releases
                    .retain(|&(g, _), _| g == generation);
                self.ring.fds = fds;

                let old_entries: Vec<WlBuffer> = self
                    .ring
                    .slot_wl_buffers
                    .drain()
                    .map(|(_, (_, _, _, _, _, _, b))| b)
                    .collect();
                for old_buf in old_entries {
                    self.retire_or_destroy_buffer(old_buf);
                }
            }
            GH_MSG_FRAME if msg_bytes >= 60 => {
                let generation = u32::from_le_bytes(buf[8..12].try_into().ok()?);
                let slot = u32::from_le_bytes(buf[12..16].try_into().ok()?);
                let _seq = u64::from_le_bytes(buf[16..24].try_into().ok()?);
                let width = u32::from_le_bytes(buf[24..28].try_into().ok()?);
                let height = u32::from_le_bytes(buf[28..32].try_into().ok()?);
                let stride = u32::from_le_bytes(buf[32..36].try_into().ok()?);
                let offset = u64::from_le_bytes(buf[36..44].try_into().ok()?);
                let fourcc = u32::from_le_bytes(buf[44..48].try_into().ok()?);
                let modifier = u64::from_le_bytes(buf[48..56].try_into().ok()?);
                let is_pq = buf[57] == CICP_TRANSFER_PQ;

                let desired_colour = if is_pq {
                    ColourProfile::HdrPq
                } else if self.color.force_srgb {
                    ColourProfile::Srgb
                } else {
                    ColourProfile::WideP3
                };

                if generation != self.ring.generation
                    || (slot as usize) >= self.ring.fds.len()
                    || width == 0
                    || height == 0
                {
                    send_gh_release(raw_fd, generation, slot);
                    return Some(());
                }

                if self.color.active_profile != desired_colour {
                    self.color.active_profile = desired_colour;
                    self.apply_colour_profile_to_windows();
                }

                if self.windows.is_empty() {
                    if self.is_desktop_mode {
                        self.create_display_window(0, width, height, None, None);
                    }
                    send_gh_release(raw_fd, generation, slot);
                    return Some(());
                }

                self.sync_source_geometry_on_frame(width, height);

                let allow_shm_fallback = self.dmabuf.is_none()
                    && std::env::var("SYMBIONT_ALLOW_SHM_FALLBACK").as_deref() == Ok("1");
                if self.dmabuf.is_none() && !allow_shm_fallback {
                    send_gh_release(raw_fd, generation, slot);
                    return Some(());
                }

                self.ring.scratch_ids.clear();
                for (&did, dw) in &self.windows {
                    if dw.configured && !dw.frame_pending {
                        self.ring.scratch_ids.push(did);
                    }
                }
                if self.ring.scratch_ids.is_empty() {
                    send_gh_release(raw_fd, generation, slot);
                    return Some(());
                }
                let mut attached_count = 0usize;
                for i in 0..self.ring.scratch_ids.len() {
                    let did = self.ring.scratch_ids[i];
                    let key = (slot, did);
                    let wl_buf = match self.ring.slot_wl_buffers.get(&key) {
                        Some((bw, bh, bs, bo, bf, bm, buf))
                            if *bw == width
                                && *bh == height
                                && *bs == stride
                                && *bo == offset
                                && *bf == fourcc
                                && *bm == modifier =>
                        {
                            buf.clone()
                        }
                        _ => {
                            if let Some((_, _, _, _, _, _, old_buf)) =
                                self.ring.slot_wl_buffers.remove(&key)
                            {
                                self.retire_or_destroy_buffer(old_buf);
                            }
                            let created = if let Some(ref dmabuf_global) = self.dmabuf {
                                let params = dmabuf_global.create_params(&self.qh, ());
                                params.add(
                                    self.ring.fds[slot as usize].as_fd(),
                                    0,
                                    offset as u32,
                                    stride,
                                    (modifier >> 32) as u32,
                                    (modifier & 0xFFFFFFFF) as u32,
                                );
                                params.create_immed(
                                    width as i32,
                                    height as i32,
                                    fourcc,
                                    Flags::empty(),
                                    &self.qh,
                                    (),
                                )
                            } else if allow_shm_fallback {
                                let pool_size = (offset as i32).saturating_add((stride as i32).saturating_mul(height as i32));
                                let pool = self.shm_state.wl_shm().create_pool(
                                    self.ring.fds[slot as usize].as_fd(),
                                    pool_size.max(4),
                                    &self.qh,
                                    (),
                                );
                                let buf = pool.create_buffer(
                                    offset as i32,
                                    width as i32,
                                    height as i32,
                                    stride as i32,
                                    wl_shm::Format::Xrgb8888,
                                    &self.qh,
                                    (),
                                );
                                pool.destroy();
                                buf
                            } else {
                                continue;
                            };
                            self.ring.slot_wl_buffers.insert(
                                key,
                                (width, height, stride, offset, fourcc, modifier, created.clone()),
                            );
                            self.ring
                                .buffer_to_slot
                                .insert(created.clone(), (generation, slot));
                            created
                        }
                    };

                    if let Some(dw) = self.windows.get_mut(&did) {
                        *self.ring.busy_refs.entry(wl_buf.clone()).or_insert(0) += 1;
                        attached_count += 1;
                        dw.attached_buffer = Some(wl_buf.clone());
                        dw.window.wl_surface().attach(Some(&wl_buf), 0, 0);

                        if self.is_desktop_mode {
                            if let Some(ref vp) = dw.viewport {
                                vp.set_source(0.0, 0.0, width as f64, height as f64);
                                vp.set_destination(dw.width as i32, dw.height as i32);
                            }
                        } else {
                            let src_x = dw.offset_x.min(width.saturating_sub(1));
                            let src_w = dw.src_width.min(width.saturating_sub(src_x)).max(1);
                            let src_h = dw.src_height.min(height).max(1);
                            if let Some(ref vp) = dw.viewport {
                                vp.set_source(src_x as f64, 0.0, src_w as f64, src_h as f64);
                                vp.set_destination(dw.width as i32, dw.height as i32);
                            }
                        }

                        dw.window.wl_surface().damage_buffer(0, 0, i32::MAX, i32::MAX);
                        dw.window.wl_surface().frame(&self.qh, dw.window.wl_surface().clone());
                        dw.frame_pending = true;
                        dw.window.wl_surface().commit();
                    }
                }
                if attached_count > 0 {
                    *self
                        .ring
                        .pending_slot_releases
                        .entry((generation, slot))
                        .or_insert(0) += attached_count;
                } else {
                    send_gh_release(raw_fd, generation, slot);
                }
            }
            GH_MSG_CURSOR_SHAPE if msg_bytes >= 36 => {
                let fd = recv_fds.drain(..).next()?;
                let width = u32::from_le_bytes(buf[12..16].try_into().ok()?);
                let height = u32::from_le_bytes(buf[16..20].try_into().ok()?);
                let pitch = u32::from_le_bytes(buf[20..24].try_into().ok()?);
                let hot_x = i32::from_le_bytes(buf[24..28].try_into().ok()?);
                let hot_y = i32::from_le_bytes(buf[28..32].try_into().ok()?);
                let size = u32::from_le_bytes(buf[32..36].try_into().ok()?);

                if width > 0
                    && height > 0
                    && pitch >= width * 4
                    && (pitch as u64 * height as u64) <= size as u64
                {
                    let pool = self
                        .shm_state
                        .wl_shm()
                        .create_pool(fd.as_fd(), size as i32, &self.qh, ());
                    let buffer = pool.create_buffer(
                        0,
                        width as i32,
                        height as i32,
                        pitch as i32,
                        wl_shm::Format::Argb8888,
                        &self.qh,
                        (),
                    );
                    pool.destroy();

                    if let Some(old_buf) = self.cursor_buffer.take() {
                        if self.cursor_buffer_busy {
                            self.ring.retired_buffers.insert(old_buf);
                        } else {
                            old_buf.destroy();
                        }
                    }
                    self.cursor_buffer = Some(buffer.clone());
                    self.cursor_buffer_busy = true;
                    self.cursor_hotspot = (hot_x, hot_y);
                    self.cursor_surface.attach(Some(&buffer), 0, 0);
                    self.cursor_surface
                        .damage_buffer(0, 0, width as i32, height as i32);
                    self.cursor_surface.commit();

                    if self.cursor_visible {
                        if let (Some(ref ptr), Some(serial)) =
                            (&self.pointer, self.last_pointer_serial)
                        {
                            ptr.set_cursor(serial, Some(&self.cursor_surface), hot_x, hot_y);
                        }
                    }
                }
            }
            GH_MSG_CURSOR_MOVE if msg_bytes >= 21 => {
                let visible = buf[16] != 0;
                if self.cursor_visible != visible {
                    self.cursor_visible = visible;
                    if let (Some(ref ptr), Some(serial)) =
                        (&self.pointer, self.last_pointer_serial)
                    {
                        ptr.set_cursor(
                            serial,
                            if visible && self.cursor_buffer.is_some() {
                                Some(&self.cursor_surface)
                            } else {
                                None
                            },
                            self.cursor_hotspot.0,
                            self.cursor_hotspot.1,
                        );
                    }
                }
            }
            _ => {}
        }

        Some(())
    }
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let sa = SigAction::new(
        SigHandler::Handler(handle_term_signal),
        SaFlags::SA_RESTART,
        SigSet::empty(),
    );
    unsafe {
        let _ = sigaction(Signal::SIGINT, &sa);
        let _ = sigaction(Signal::SIGTERM, &sa);
    }

    let args: Vec<String> = std::env::args().collect();
    let is_desktop_mode = args.iter().any(|arg| arg == "--desktop" || arg == "-d");
    let force_srgb = args.iter().any(|arg| arg == "--srgb");
    let run_dir =
        std::env::var("SYMBIONT_RUN_DIR").unwrap_or_else(|_| "/run/symbiont".to_string());

    let conn = Connection::connect_to_env()?;
    let (globals, event_queue) = wayland_client::globals::registry_queue_init(&conn)?;
    let qh = event_queue.handle();

    let compositor_state = CompositorState::bind(&globals, &qh)?;
    let shm_state = Shm::bind(&globals, &qh)?;
    let cursor_surface = compositor_state.create_surface(&qh);
    let xdg_shell_state = XdgShell::bind(&globals, &qh)?;
    let dmabuf: Option<ZwpLinuxDmabufV1> = globals.bind(&qh, 3..=4, ()).ok();
    let tablet_manager: Option<ZwpTabletManagerV2> = globals.bind(&qh, 1..=1, ()).ok();
    let viewporter: Option<WpViewporter> = globals.bind(&qh, 1..=1, ()).ok();
    let pointer_constraints: Option<ZwpPointerConstraintsV1> = globals.bind(&qh, 1..=1, ()).ok();
    let relative_pointer_manager: Option<ZwpRelativePointerManagerV1> =
        globals.bind(&qh, 1..=1, ()).ok();
    let shortcuts_inhibit_manager: Option<ZwpKeyboardShortcutsInhibitManagerV1> =
        globals.bind(&qh, 1..=1, ()).ok();
    let data_device_manager: Option<WlDataDeviceManager> = globals.bind(&qh, 1..=3, ()).ok();
    let cursor_shape_manager: Option<WpCursorShapeManagerV1> = globals.bind(&qh, 1..=1, ()).ok();
    let color_manager: Option<WpColorManagerV1> = globals.bind(&qh, 1..=1, ()).ok();

    let studio_p3_desc = color_manager.as_ref().map(|cm| {
        let creator = cm.create_parametric_creator(&qh, ());
        creator.set_primaries_named(Primaries::DisplayP3);
        creator.set_tf_named(TransferFunction::Gamma22);
        creator.create(&qh, ())
    });

    let srgb_desc = color_manager.as_ref().map(|cm| {
        let creator = cm.create_parametric_creator(&qh, ());
        creator.set_primaries_named(Primaries::Srgb);
        creator.set_tf_named(TransferFunction::Srgb);
        creator.create(&qh, ())
    });

    let hdr_pq_desc = color_manager.as_ref().map(|cm| {
        let creator = cm.create_parametric_creator(&qh, ());
        creator.set_primaries_named(Primaries::Bt2020);
        creator.set_tf_named(TransferFunction::St2084Pq);
        creator.create(&qh, ())
    });

    let gh_frames_sock = format!("{}/run/frames.sock", run_dir);
    let frame_fd = connect_gh_frame_socket(&gh_frames_sock).ok();

    let input_stream = Arc::new(Mutex::new(None));
    let input_connecting = Arc::new(AtomicBool::new(false));
    let focus_stream = UnixStream::connect(format!("{}/focus.sock", run_dir)).ok();

    let viewer_sock_path = format!("{}/viewer.sock", run_dir);
    let viewer_listener = if !is_desktop_mode {
        if Path::new(&viewer_sock_path).exists() {
            let _ = fs::remove_file(&viewer_sock_path);
        }
        let listener = UnixListener::bind(&viewer_sock_path).ok();
        if let Some(ref l) = listener {
            let _ = fs::set_permissions(&viewer_sock_path, fs::Permissions::from_mode(0o660));
            let _ = l.set_nonblocking(true);
            if let Ok(mut ctrl) = UnixStream::connect(format!("{}/guest-ctrl.sock", run_dir)) {
                let _ = ctrl.write_all(b"SYNC_HEADS\n");
            }
        }
        listener
    } else {
        None
    };

    let mut app = ViewerApp {
        conn: conn.clone(),
        run_dir: run_dir.clone(),
        registry_state: RegistryState::new(&globals),
        seat_state: SeatState::new(&globals, &qh),
        shm_state,
        cursor_surface,
        cursor_buffer: None,
        cursor_buffer_busy: false,
        cursor_hotspot: (0, 0),
        cursor_visible: true,
        last_pointer_serial: None,
        last_input_serial: None,
        output_state: OutputState::new(&globals, &qh),
        compositor_state,
        xdg_shell_state,
        is_desktop_mode,
        windows: HashMap::new(),
        active_display_id: if is_desktop_mode { 0 } else { 1 },
        has_focus: false,
        ring: RingState::default(),
        viewporter,
        dmabuf,
        color: ColorState {
            manager: color_manager,
            srgb_desc,
            srgb_desc_ready: false,
            p3_desc: studio_p3_desc,
            p3_desc_ready: false,
            hdr_pq_desc,
            hdr_pq_desc_ready: false,
            active_profile: if force_srgb {
                ColourProfile::Srgb
            } else {
                ColourProfile::WideP3
            },
            force_srgb,
        },
        cursor_shape_manager,
        cursor_shape_device: None,
        pen: PenState {
            manager: tablet_manager,
            ..Default::default()
        },
        pointer_constraints,
        relative_pointer_manager,
        pointer: None,
        keyboard: None,
        locked_pointer: None,
        relative_pointer: None,
        is_relative_mode: false,
        relative_trigger_button: None,
        shift_pressed: false,
        alt_pressed: false,
        shortcuts_inhibit_manager,
        shortcuts_inhibitor: None,
        seat: None,
        clip_dnd: ClipboardDndState {
            manager: data_device_manager,
            ..Default::default()
        },
        frame_fd,
        frame_source_registered: false,
        input_stream,
        input_connecting,
        last_input_reconnect: Instant::now() - Duration::from_secs(5),
        focus_stream,
        last_reconnect_attempt: Instant::now() - Duration::from_secs(5),
        running: true,
        qh,
    };

    let initial_seats: Vec<WlSeat> = app.seat_state.seats().collect();
    let init_qh = app.qh.clone();
    for seat in &initial_seats {
        app.attach_seat(seat, &init_qh);
    }

    app.ensure_input_stream();

    if is_desktop_mode {
        app.create_display_window(0, 2560, 1440, None, None);
    }

    let mut event_loop: EventLoop<ViewerApp> = EventLoop::try_new()?;
    let loop_handle = event_loop.handle();

    WaylandSource::new(conn, event_queue).insert(loop_handle.clone())?;

    let bound_viewer_sock = viewer_listener.is_some();
    if let Some(listener) = viewer_listener {
        loop_handle.insert_source(
            Generic::new(listener, Interest::READ, Mode::Level),
            |_readiness, listener, state: &mut ViewerApp| {
                while let Ok((stream, _)) = listener.accept() {
                    state.handle_control_client(stream);
                }
                Ok(PostAction::Continue)
            },
        )?;
    }

    let mut resizes_to_send: Vec<(u32, u32, u32)> = Vec::new();
    while app.running {
        if SHUTDOWN_REQUESTED.load(Ordering::Relaxed) {
            app.running = false;
            break;
        }
        if !app.frame_source_registered {
            if app.frame_fd.is_none()
                && app.last_reconnect_attempt.elapsed() >= Duration::from_millis(500)
            {
                app.last_reconnect_attempt = Instant::now();
                app.frame_fd = connect_gh_frame_socket(&gh_frames_sock).ok();
            }
            if let Some(ref fd) = app.frame_fd {
                if let Ok(dup_fd) = fd.try_clone() {
                    if loop_handle
                        .insert_source(
                            Generic::new(dup_fd, Interest::READ, Mode::Level),
                            |_readiness, _fd, state: &mut ViewerApp| {
                                while state.try_recv_gh_packet().is_some() {}
                                if state.frame_fd.is_none() {
                                    Ok(PostAction::Remove)
                                } else {
                                    Ok(PostAction::Continue)
                                }
                            },
                        )
                        .is_ok()
                    {
                        app.frame_source_registered = true;
                    }
                }
            }
        }

        let mut min_timeout: Option<Duration> = Some(Duration::from_millis(250));

        for dw in app.windows.values() {
            if !dw.is_resizing {
                if let (Some(_), Some(t)) = (dw.pending_resize, dw.last_resize_time) {
                    let elapsed = t.elapsed();
                    let rem = if elapsed >= Duration::from_millis(200) {
                        Duration::ZERO
                    } else {
                        Duration::from_millis(200) - elapsed
                    };
                    min_timeout = match min_timeout {
                        Some(curr) => Some(curr.min(rem)),
                        None => Some(rem),
                    };
                }
            }
        }

        event_loop.dispatch(min_timeout, &mut app)?;

        resizes_to_send.clear();
        let now = Instant::now();
        for dw in app.windows.values_mut() {
            if !dw.is_resizing {
                if let (Some((w, h)), Some(t)) = (dw.pending_resize, dw.last_resize_time) {
                    if t.elapsed() >= Duration::from_millis(200) {
                        let aligned_w = (w & !3).max(64);
                        let aligned_h = (h & !3).max(64);
                        resizes_to_send.push((dw.display_id, aligned_w, aligned_h));
                        if !app.is_desktop_mode {
                            dw.expected_frame_size = Some((aligned_w, aligned_h));
                            dw.resize_sent_at = Some(now);
                        }
                        dw.pending_resize = None;
                        dw.last_resize_time = None;
                    }
                }
            }
        }

        for &(display_id, w, h) in &resizes_to_send {
            app.send_resize_command(display_id, w, h);
        }
    }

    app.notify_focus(false);
    if bound_viewer_sock {
        let _ = fs::remove_file(&viewer_sock_path);
    }
    Ok(())
}


#[cfg(test)]
mod symbiont_abi_fixture_tests {
    use super::*;


    #[test]
    fn export_input_packet_abi_fixture() {
        let pkt = InputPacket {
            event_type: InputEventType::TabletFrame as u8,
            display_id: 3,
            flags: 0x05,
            pad: 0,
            code: 0x1234,
            pad2: 0,
            value: -424242,
            pad3: 0,
            x: 1234.5,
            y: 678.25,
            pressure: 0.875,
            tilt_x: -15.5,
            tilt_y: 22.75,
            timestamp_us: 0x0102_0304_0506_0708,
        };
        let raw = pkt.as_bytes();
        assert_eq!(raw.len(), 64);
        assert_eq!(raw[0], InputEventType::TabletFrame as u8);
        assert_eq!(raw[1], 3);
        assert_eq!(raw[2], 0x05);
        if let Ok(out_path) = std::env::var("SYMBIONT_ABI_FIXTURE_OUT") {
            std::fs::write(&out_path, raw).expect("InputPacket ABI fixture írása sikertelen");
        }
    }
}

#[cfg(test)]
mod symbiont_extra_tests {
    use super::*;

    #[test]
    fn test_translate_host_to_guest_paths() {
        assert_eq!(translate_host_to_guest_path("file:///nitro/creative_projects/Mil%C3%A9na%2001/a.psd").as_deref(), Some(r"Z:\Miléna 01\a.psd"));
        assert_eq!(translate_host_to_guest_path("file:///nitro/render_cache/export_queue/x.mov").as_deref(), Some(r"Y:\export_queue\x.mov"));
        assert_eq!(translate_host_to_guest_path("file:///nitro/adobe_scratch/tmp.raw").as_deref(), Some(r"X:\tmp.raw"));
        assert_eq!(translate_host_to_guest_path("file:///nitro/win_apps/Adobe/ps.exe").as_deref(), Some(r"W:\Adobe\ps.exe"));
        assert_eq!(translate_host_to_guest_path("file:///pool/creative_assets/font.otf").as_deref(), Some(r"V:\font.otf"));
        assert_eq!(translate_host_to_guest_path("file:///nitro/win_appdata_static/lut.cube").as_deref(), Some(r"U:\lut.cube"));
        assert!(translate_host_to_guest_path("file:///etc/passwd").is_none());
        assert!(translate_host_to_guest_path("https://example.com/a.psd").is_none());
        assert!(translate_host_to_guest_path("file:///nitro/creative_projects/../../etc/passwd").is_none());
        assert!(translate_host_to_guest_path("file:///nitro/creative_projects/%2e%2e/etc/passwd").is_none());
        assert!(translate_host_to_guest_path("file:///nitro/creative_projects_evil/a.psd").is_none());
    }

    #[test]
    fn test_outbound_resize_and_dnd_packets() {
        let resize = InputPacket { event_type: InputEventType::DisplayResize as u8, display_id: 2, x: f64::from(2563u32 & !3), y: f64::from(1441u32 & !3), ..Default::default() };
        assert_eq!(resize.as_bytes().len(), 64);
        let dnd = InputPacket { event_type: InputEventType::DragDropPath as u8, display_id: 1, x: 120.0, y: 80.0, ..Default::default() };
        assert_eq!(dnd.as_bytes().len(), 64);
    }
}

#[cfg(test)]
mod symbiont_vsock_wire_tests {
    use super::*;

    #[test]
    fn test_vsock_input_wire() {
        if std::env::var("SYMBIONT_VSOCK_CID").is_err() {
            return;
        }
        let mut f = try_open_guest_vsock_input()
            .expect("try_open_guest_vsock_input() nem csatlakozott a loopback AF_VSOCK szerverhez");
        let resize = InputPacket {
            event_type: InputEventType::DisplayResize as u8,
            display_id: 2,
            code: 2,
            x: 1920.0,
            y: 1080.0,
            ..Default::default()
        };
        let close = InputPacket {
            event_type: InputEventType::DisplayClose as u8,
            display_id: 2,
            code: 2,
            ..Default::default()
        };
        let path = translate_host_to_guest_path("file:///nitro/creative_projects/a.psd")
            .expect("translate_host_to_guest_path hiba");
        let dnd = InputPacket {
            event_type: InputEventType::DragDropPath as u8,
            display_id: 1,
            value: path.len() as i32,
            x: 0.5,
            y: 0.25,
            ..Default::default()
        };
        std::io::Write::write_all(&mut f, resize.as_bytes()).expect("resize írási hiba");
        std::io::Write::write_all(&mut f, close.as_bytes()).expect("close írási hiba");
        std::io::Write::write_all(&mut f, dnd.as_bytes()).expect("dnd header írási hiba");
        std::io::Write::write_all(&mut f, path.as_bytes()).expect("dnd payload írási hiba");
    }
}
