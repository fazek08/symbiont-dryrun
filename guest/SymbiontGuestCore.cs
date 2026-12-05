using System;
using System.Buffers.Binary;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Channels;
using System.Threading.Tasks;
using System.Windows.Forms;

namespace SymbiontGuestCore
{
    public enum InputEventType : byte
    {
        MouseMoveAbs = 1,
        MouseMoveRel = 2,
        MouseButton = 3,
        MouseScroll = 4,
        KeyboardKey = 5,
        DisplayResize = 12,
        DragDropPath = 13,
        ClipboardSync = 14,
        DisplayClose = 15,
        TabletFrame = 16
    }

    [StructLayout(LayoutKind.Sequential, Pack = 1)]
    public struct InputPacket
    {
        public byte EventType;
        public byte DisplayId;
        public byte Flags;
        public byte Pad;
        public ushort Code;
        public ushort Pad2;
        public int Value;
        public int Pad3;
        public double X;
        public double Y;
        public double Pressure;
        public double TiltX;
        public double TiltY;
        public ulong TimestampUs;
    }

    public sealed class VSockEndPoint : EndPoint
    {
        public static readonly AddressFamily AfVsock = ResolveVsockAddressFamily();
        public const uint VmaddrCidAny = 0xFFFFFFFF;
        public const uint VmaddrCidHost = 2;

        public uint Cid { get; }
        public uint Port { get; }

        private static AddressFamily ResolveVsockAddressFamily()
        {
            _ = Socket.OSSupportsIPv4;
            try
            {
                int bufferSize = 0;
                NativeMethods.WSAEnumProtocolsW(null, IntPtr.Zero, ref bufferSize);
                if (bufferSize > 0)
                {
                    IntPtr buffer = Marshal.AllocHGlobal(bufferSize);
                    try
                    {
                        int count = NativeMethods.WSAEnumProtocolsW(null, buffer, ref bufferSize);
                        if (count > 0)
                        {
                            int structSize = Marshal.SizeOf<NativeMethods.WSAPROTOCOL_INFOW>();
                            for (int i = 0; i < count; i++)
                            {
                                IntPtr currentPtr = IntPtr.Add(buffer, i * structSize);
                                var protoInfo = Marshal.PtrToStructure<NativeMethods.WSAPROTOCOL_INFOW>(currentPtr);
                                if (!string.IsNullOrEmpty(protoInfo.szProtocol) &&
                                    protoInfo.szProtocol.Contains("VSOCK", StringComparison.OrdinalIgnoreCase))
                                {
                                    return (AddressFamily)protoInfo.iAddressFamily;
                                }
                            }
                        }
                    }
                    finally
                    {
                        Marshal.FreeHGlobal(buffer);
                    }
                }
            }
            catch { }
            return (AddressFamily)40;
        }

        public VSockEndPoint(uint cid, uint port)
        {
            Cid = cid;
            Port = port;
        }

        public override AddressFamily AddressFamily => AfVsock;

        public override SocketAddress Serialize()
        {
            var sa = new SocketAddress(AfVsock, 16);
            BitConverter.GetBytes(Port).CopyTo(sa.Buffer.Span.Slice(4, 4));
            BitConverter.GetBytes(Cid).CopyTo(sa.Buffer.Span.Slice(8, 4));
            return sa;
        }

        public override EndPoint Create(SocketAddress socketAddress)
        {
            uint port = BitConverter.ToUInt32(socketAddress.Buffer.Span.Slice(4, 4));
            uint cid = BitConverter.ToUInt32(socketAddress.Buffer.Span.Slice(8, 4));
            return new VSockEndPoint(cid, port);
        }
    }

    internal static class NativeMethods
    {
        public static readonly Guid GUID_DEVINTERFACE_ZAKO_VDD_CONTROL =
            new(0xDA9F8C2B, 0x7E4F, 0x49A1, 0x9D, 0x4E, 0x6F, 0x2B, 0x0E, 0x1A, 0x0C, 0x4D);

        public const uint IOCTL_VDD_COMMAND = 0x0022A000;
        public const int ENUM_CURRENT_SETTINGS = -1;

        public const int SM_XVIRTUALSCREEN = 76;
        public const int SM_YVIRTUALSCREEN = 77;
        public const int SM_CXVIRTUALSCREEN = 78;
        public const int SM_CYVIRTUALSCREEN = 79;

        public const int GWL_STYLE = -16;
        public const int GWL_EXSTYLE = -20;
        public const uint WS_POPUP = 0x80000000;
        public const uint WS_VISIBLE = 0x10000000;
        public const uint WS_EX_TOOLWINDOW = 0x00000080;
        public const uint SWP_SHOWWINDOW = 0x0040;
        public const uint SWP_FRAMECHANGED = 0x0020;
        public const int SW_RESTORE = 9;
        public const uint WM_DROPFILES = 0x0233;
        public const int WM_CLIPBOARDUPDATE = 0x031D;

        public const uint TOKEN_ADJUST_PRIVILEGES = 0x0020;
        public const uint TOKEN_QUERY = 0x0008;
        public const uint SE_PRIVILEGE_ENABLED = 0x00000002;

        public const int ProcessMemoryPriority = 0;
        public const uint MEMORY_PRIORITY_VERY_LOW = 1;
        public const uint MEMORY_PRIORITY_NORMAL = 5;

        public const uint PT_PEN = 0x00000003;
        public const uint POINTER_FEEDBACK_NONE = 0x00000003;
        public const uint POINTER_FLAG_NONE = 0x00000000;
        public const uint POINTER_FLAG_INRANGE = 0x00000002;
        public const uint POINTER_FLAG_INCONTACT = 0x00000004;
        public const uint POINTER_FLAG_FIRSTBUTTON = 0x00000010;
        public const uint POINTER_FLAG_SECONDBUTTON = 0x00000020;
        public const uint POINTER_FLAG_DOWN = 0x00010000;
        public const uint POINTER_FLAG_UPDATE = 0x00020000;
        public const uint POINTER_FLAG_UP = 0x00040000;
        public const uint PEN_FLAG_NONE = 0x00000000;
        public const uint PEN_FLAG_BARREL = 0x00000001;
        public const uint PEN_FLAG_INVERTED = 0x00000002;
        public const uint PEN_FLAG_ERASER = 0x00000004;
        public const uint PEN_MASK_PRESSURE = 0x00000001;
        public const uint PEN_MASK_TILT_X = 0x00000004;
        public const uint PEN_MASK_TILT_Y = 0x00000008;

        [StructLayout(LayoutKind.Sequential)]
        public struct WSAPROTOCOLCHAIN
        {
            public int ChainLen;
            [MarshalAs(UnmanagedType.ByValArray, SizeConst = 7)]
            public uint[] ChainEntries;
        }

        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        public struct WSAPROTOCOL_INFOW
        {
            public uint dwServiceFlags1;
            public uint dwServiceFlags2;
            public uint dwServiceFlags3;
            public uint dwServiceFlags4;
            public uint dwProviderFlags;
            public Guid ProviderId;
            public uint dwCatalogEntryId;
            public WSAPROTOCOLCHAIN ProtocolChain;
            public int iVersion;
            public int iAddressFamily;
            public int iMaxSockAddr;
            public int iMinSockAddr;
            public int iSocketType;
            public int iProtocol;
            public int iProtocolMaxOffset;
            public int iNetworkByteOrder;
            public int iSecurityScheme;
            public uint dwMessageSize;
            public uint dwProviderReserved;
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 256)]
            public string szProtocol;
        }

        [DllImport("ws2_32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern int WSAEnumProtocolsW(int[]? lpiProtocols, IntPtr lpProtocolBuffer, ref int lpdwBufferLength);

        [StructLayout(LayoutKind.Sequential)]
        public struct LUID { public uint LowPart; public int HighPart; }

        [StructLayout(LayoutKind.Sequential)]
        public struct TOKEN_PRIVILEGES
        {
            public uint PrivilegeCount;
            public LUID Luid;
            public uint Attributes;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct MEMORY_PRIORITY_INFORMATION { public uint MemoryPriority; }

        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        public struct DISPLAY_DEVICEW
        {
            public int cb;
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)]
            public string DeviceName;
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)]
            public string DeviceString;
            public uint StateFlags;
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)]
            public string DeviceID;
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)]
            public string DeviceKey;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct RECT { public int Left; public int Top; public int Right; public int Bottom; }

        [StructLayout(LayoutKind.Sequential)]
        public struct POINT { public int X; public int Y; }

        [StructLayout(LayoutKind.Sequential)]
        public struct POINTER_INFO
        {
            public uint pointerType;
            public uint pointerId;
            public uint frameId;
            public uint pointerFlags;
            public IntPtr sourceDevice;
            public IntPtr hwndTarget;
            public POINT ptPixelLocation;
            public POINT ptHimetricLocation;
            public POINT ptPixelLocationRaw;
            public POINT ptHimetricLocationRaw;
            public uint dwTime;
            public uint historyCount;
            public int InputData;
            public uint dwKeyStates;
            public ulong PerformanceCount;
            public int ButtonChangeType;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct POINTER_PEN_INFO
        {
            public POINTER_INFO pointerInfo;
            public uint penFlags;
            public uint penMask;
            public uint pressure;
            public uint rotation;
            public int tiltX;
            public int tiltY;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct POINTER_TYPE_INFO
        {
            public uint type;
            public POINTER_PEN_INFO penInfo;
        }

        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Auto)]
        public struct MEMORYSTATUSEX
        {
            public uint dwLength;
            public uint dwMemoryLoad;
            public ulong ullTotalPhys;
            public ulong ullAvailPhys;
            public ulong ullTotalPageFile;
            public ulong ullAvailPageFile;
            public ulong ullTotalVirtual;
            public ulong ullAvailVirtual;
            public ulong ullAvailExtendedVirtual;
        }

        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        public struct DEVMODEW
        {
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)]
            public string dmDeviceName;
            public ushort dmSpecVersion;
            public ushort dmDriverVersion;
            public ushort dmSize;
            public ushort dmDriverExtra;
            public uint dmFields;
            public int dmPositionX;
            public int dmPositionY;
            public uint dmDisplayOrientation;
            public uint dmDisplayFixedOutput;
            public short dmColor;
            public short dmDuplex;
            public short dmYResolution;
            public short dmTTOption;
            public short dmCollate;
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)]
            public string dmFormName;
            public ushort dmLogPixels;
            public uint dmBitsPerPel;
            public uint dmPelsWidth;
            public uint dmPelsHeight;
            public uint dmDisplayFlags;
            public uint dmDisplayFrequency;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct DROPFILES
        {
            public uint pFiles;
            public POINT pt;
            [MarshalAs(UnmanagedType.Bool)]
            public bool fNC;
            [MarshalAs(UnmanagedType.Bool)]
            public bool fWide;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct INPUT
        {
            public uint type;
            public InputUnion U;
        }

        [StructLayout(LayoutKind.Explicit)]
        public struct InputUnion
        {
            [FieldOffset(0)] public MOUSEINPUT mi;
            [FieldOffset(0)] public KEYBDINPUT ki;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct MOUSEINPUT
        {
            public int dx;
            public int dy;
            public uint mouseData;
            public uint dwFlags;
            public uint time;
            public IntPtr dwExtraInfo;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct KEYBDINPUT
        {
            public ushort wVk;
            public ushort wScan;
            public uint dwFlags;
            public uint time;
            public IntPtr dwExtraInfo;
        }

        public delegate void WinEventDelegate(IntPtr hWinEventHook, uint eventType, IntPtr hwnd, int idObject, int idChild, uint dwEventThread, uint dwmsEventTime);

        [DllImport("cfgmgr32.dll", CharSet = CharSet.Unicode)]
        public static extern uint CM_Get_Device_Interface_List_SizeW(out uint pulLen, ref Guid InterfaceClassGuid, string? pDeviceID, uint ulFlags);

        [DllImport("cfgmgr32.dll", CharSet = CharSet.Unicode)]
        public static extern uint CM_Get_Device_Interface_ListW(ref Guid InterfaceClassGuid, string? pDeviceID, char[] Buffer, uint BufferLen, uint ulFlags);

        [DllImport("advapi32.dll", SetLastError = true)]
        public static extern bool OpenProcessToken(IntPtr ProcessHandle, uint DesiredAccess, out IntPtr TokenHandle);

        [DllImport("advapi32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
        public static extern bool LookupPrivilegeValueW(string? lpSystemName, string lpName, out LUID lpLuid);

        [DllImport("advapi32.dll", SetLastError = true)]
        public static extern bool AdjustTokenPrivileges(IntPtr TokenHandle, bool DisableAllPrivileges, ref TOKEN_PRIVILEGES NewState, uint BufferLength, IntPtr PreviousState, IntPtr ReturnLength);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern bool CloseHandle(IntPtr hObject);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern bool SetProcessInformation(IntPtr hProcess, int ProcessInformationClass, ref MEMORY_PRIORITY_INFORMATION ProcessInformation, int ProcessInformationSize);

        [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
        public static extern IntPtr CreateFileW(string lpFileName, uint dwDesiredAccess, uint dwShareMode, IntPtr lpSecurityAttributes, uint dwCreationDisposition, uint dwFlagsAndAttributes, IntPtr hTemplateFile);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern bool DeviceIoControl(IntPtr hDevice, uint dwIoControlCode, IntPtr lpInBuffer, uint nInBufferSize, IntPtr lpOutBuffer, uint nOutBufferSize, out uint lpBytesReturned, IntPtr lpOverlapped);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        public static extern bool GlobalMemoryStatusEx(ref MEMORYSTATUSEX lpBuffer);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern IntPtr GlobalAlloc(uint uFlags, UIntPtr dwBytes);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern IntPtr GlobalLock(IntPtr hMem);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern bool GlobalUnlock(IntPtr hMem);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern IntPtr GlobalFree(IntPtr hMem);

        [DllImport("ntdll.dll")]
        public static extern int NtSetSystemInformation(int SystemInformationClass, ref int SystemInformation, int SystemInformationLength);

        [DllImport("psapi.dll", SetLastError = true)]
        public static extern bool EmptyWorkingSet(IntPtr hProcess);

        [DllImport("powrprof.dll", SetLastError = true)]
        public static extern bool SetSuspendState(bool hibernate, bool forceCritical, bool disableWakeEvent);

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        public static extern bool EnumDisplayDevicesW(string? lpDevice, uint iDevNum, ref DISPLAY_DEVICEW lpDisplayDevice, uint dwFlags);

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        public static extern bool EnumDisplaySettingsW(string? lpszDeviceName, int iModeNum, ref DEVMODEW lpDevMode);

        [DllImport("user32.dll")]
        public static extern IntPtr GetForegroundWindow();

        [DllImport("user32.dll")]
        public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);

        [DllImport("user32.dll")]
        public static extern int GetSystemMetrics(int nIndex);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern IntPtr CreateSyntheticPointerDevice(uint pointerType, ulong maxCount, uint mode);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool DestroySyntheticPointerDevice(IntPtr device);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool InjectSyntheticPointerInput(IntPtr device, [In] POINTER_TYPE_INFO[] pointerInfo, uint count);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern uint SendInput(uint nInputs, [In] INPUT[] pInputs, int cbSize);

        [DllImport("user32.dll")]
        public static extern IntPtr WindowFromPoint(POINT Point);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool ScreenToClient(IntPtr hWnd, ref POINT lpPoint);

        [DllImport("user32.dll")]
        public static extern IntPtr GetAncestor(IntPtr hwnd, uint gaFlags);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool PostMessageW(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern int GetWindowLongW(IntPtr hWnd, int nIndex);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern int SetWindowLongW(IntPtr hWnd, int nIndex, uint dwNewLong);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);

        [DllImport("user32.dll")]
        public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

        [DllImport("user32.dll")]
        public static extern bool IsIconic(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool IsZoomed(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool IsWindow(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool IsHungAppWindow(IntPtr hWnd);
        [DllImport("user32.dll")]
        public static extern bool SetForegroundWindow(IntPtr hWnd);
        [DllImport("user32.dll")]
        public static extern bool BringWindowToTop(IntPtr hWnd);
        [DllImport("user32.dll")]
        public static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool fAttach);
        [DllImport("kernel32.dll")]
        public static extern uint GetCurrentThreadId();
        [DllImport("user32.dll")]
        public static extern IntPtr MonitorFromWindow(IntPtr hwnd, uint dwFlags);
        [DllImport("shcore.dll")]
        public static extern int GetDpiForMonitor(IntPtr hmonitor, int dpiType, out uint dpiX, out uint dpiY);
        [StructLayout(LayoutKind.Sequential)]
        public struct DISPLAYCONFIG_DEVICE_INFO_HEADER { public int type; public int size; public LUID adapterId; public uint id; }
        [StructLayout(LayoutKind.Sequential)]
        public struct DISPLAYCONFIG_SOURCE_DPI_SCALE_GET { public DISPLAYCONFIG_DEVICE_INFO_HEADER header; public int minScaleRel; public int curScaleRel; public int maxScaleRel; }
        [StructLayout(LayoutKind.Sequential)]
        public struct DISPLAYCONFIG_SOURCE_DPI_SCALE_SET { public DISPLAYCONFIG_DEVICE_INFO_HEADER header; public int scaleRel; }
        [StructLayout(LayoutKind.Sequential)]
        public struct DISPLAYCONFIG_PATH_SOURCE_INFO { public LUID adapterId; public uint id; public uint modeInfoIdx; public uint statusFlags; }
        [StructLayout(LayoutKind.Sequential)]
        public struct DISPLAYCONFIG_PATH_TARGET_INFO { public LUID adapterId; public uint id; public uint modeInfoIdx; public int outputTechnology; public int rotation; public int scaling; public uint refreshRateNum; public uint refreshRateDen; public int scanLineOrdering; public int targetAvailable; public uint statusFlags; }
        [StructLayout(LayoutKind.Sequential)]
        public struct DISPLAYCONFIG_PATH_INFO { public DISPLAYCONFIG_PATH_SOURCE_INFO sourceInfo; public DISPLAYCONFIG_PATH_TARGET_INFO targetInfo; public uint flags; }
        [StructLayout(LayoutKind.Sequential)]
        public struct DISPLAYCONFIG_MODE_INFO { public int infoType; public uint id; public LUID adapterId; [MarshalAs(UnmanagedType.ByValArray, SizeConst = 48)] public byte[] data; }
        [DllImport("user32.dll")]
        public static extern int GetDisplayConfigBufferSizes(uint flags, out uint numPathArrayElements, out uint numModeInfoArrayElements);
        [DllImport("user32.dll")]
        public static extern int QueryDisplayConfig(uint flags, ref uint numPathArrayElements, [Out] DISPLAYCONFIG_PATH_INFO[] pathArray, ref uint numModeInfoArrayElements, [Out] DISPLAYCONFIG_MODE_INFO[] modeInfoArray, IntPtr currentTopologyId);
        [DllImport("user32.dll")]
        public static extern int DisplayConfigGetDeviceInfo(ref DISPLAYCONFIG_SOURCE_DPI_SCALE_GET requestPacket);
        [DllImport("user32.dll")]
        public static extern int DisplayConfigSetDeviceInfo(ref DISPLAYCONFIG_SOURCE_DPI_SCALE_SET requestPacket);

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        public static extern int ChangeDisplaySettingsExW(string lpszDeviceName, ref DEVMODEW lpDevMode, IntPtr hwnd, uint dwflags, IntPtr lParam);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool AddClipboardFormatListener(IntPtr hwnd);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool IsWindowVisible(IntPtr hWnd);

        [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern uint PrivateExtractIconsW(string szFileName, int nIconIndex, int cxIcon, int cyIcon, IntPtr[] phicon, uint[] piconid, uint nIcons, uint flags);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool DestroyIcon(IntPtr hIcon);

        [DllImport("user32.dll")]
        public static extern IntPtr SetWinEventHook(uint eventMin, uint eventMax, IntPtr hmodWinEventProc, WinEventDelegate lpfnWinEventProc, uint idProcess, uint idThread, uint dwFlags);

        [ComImport, Guid("00021401-0000-0000-C000-000000000046")]
        public class ShellLink { }

        [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), Guid("000214F9-0000-0000-C000-000000000046")]
        public interface IShellLinkW
        {
            void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszFile, int cchMaxPath, IntPtr pfd, uint fFlags);
            void GetIDList(out IntPtr ppidl);
            void SetIDList(IntPtr pidl);
            void GetDescription([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszName, int cchMaxName);
            void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string pszName);
            void GetWorkingDirectory([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszDir, int cchMaxPath);
            void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string pszDir);
            void GetArguments([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszArgs, int cchMaxPath);
            void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string pszArgs);
            void GetHotkey(out short pwHotkey);
            void SetHotkey(short wHotkey);
            void GetShowCmd(out int piShowCmd);
            void SetShowCmd(int iShowCmd);
            void GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszIconPath, int cchIconPath, out int piIcon);
            void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string pszIconPath, int iIcon);
            void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string pszPathRel, uint dwReserved);
            void Resolve(IntPtr hwnd, uint fFlags);
            void SetPath([MarshalAs(UnmanagedType.LPWStr)] string pszFile);
        }

        [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), Guid("0000010b-0000-0000-C000-000000000046")]
        public interface IPersistFile
        {
            void GetClassID(out Guid pClassID);
            [PreserveSig] int IsDirty();
            void Load([MarshalAs(UnmanagedType.LPWStr)] string pszFileName, uint dwMode);
            void Save([MarshalAs(UnmanagedType.LPWStr)] string pszFileName, [MarshalAs(UnmanagedType.Bool)] bool fRemember);
            void SaveCompleted([MarshalAs(UnmanagedType.LPWStr)] string pszFileName);
            void GetCurFile([MarshalAs(UnmanagedType.LPWStr)] out string ppszFileName);
        }

        [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), Guid("6007896c-3244-4afd-bf18-a6d3beda5023")]
        public interface IDXGIDevice3
        {
            void SetPrivateData();
            void SetPrivateDataInterface();
            void GetPrivateData();
            void GetParent();
            void GetAdapter();
            void CreateSurface();
            void QueryResourceResidency();
            void SetGPUThreadPriority();
            void GetGPUThreadPriority();
            void SetMaximumFrameLatency();
            void GetMaximumFrameLatency();
            void OfferResources();
            void ReclaimResources();
            void EnqueueSetEvent();
            void Trim();
        }

        [DllImport("d3d11.dll")]
        public static extern int D3D11CreateDevice(
            IntPtr pAdapter, int DriverType, IntPtr Software, uint Flags,
            IntPtr pFeatureLevels, uint FeatureLevels, uint SDKVersion,
            out IntPtr ppDevice, out int pFeatureLevel, out IntPtr ppImmediateContext);

        private static IDXGIDevice3? _cachedDxgiDevice;
        private static readonly object DxgiLock = new();

        public static void TrimDxgiMemory()
        {
            lock (DxgiLock)
            {
                try
                {
                    if (_cachedDxgiDevice == null)
                    {
                        int hr = D3D11CreateDevice(IntPtr.Zero, 1, IntPtr.Zero, 0, IntPtr.Zero, 0, 7, out IntPtr devPtr, out _, out IntPtr ctxPtr);
                        if (ctxPtr != IntPtr.Zero) Marshal.Release(ctxPtr);
                        if (hr == 0 && devPtr != IntPtr.Zero)
                        {
                            try { _cachedDxgiDevice = Marshal.GetObjectForIUnknown(devPtr) as IDXGIDevice3; }
                            finally { Marshal.Release(devPtr); }
                        }
                    }
                    _cachedDxgiDevice?.Trim();
                }
                catch { _cachedDxgiDevice = null; }
            }
        }
    }

    public static class Program
    {
        private sealed record AppEntry(string slug, string name, int displayId, string exec);

        private sealed class HeadSession
        {
            public uint DisplayId { get; set; }
            public int OffsetX { get; set; }
            public int OffsetY { get; set; }
            public int Width { get; set; }
            public int Height { get; set; }
            public IntPtr Hwnd { get; set; }
            public Process? AppProcess { get; set; }
            public DateTime LastCloseRequestUtc { get; set; }
        }

        private static readonly List<string> StagedModes = new()
        {
            "2560x1440x120", "5120x1440x120", "7680x1440x120",
            "1920x1080x120", "3840x1080x120", "5760x1080x120"
        };
        private static bool _modesPushed = false;
        private static readonly ConcurrentDictionary<uint, HeadSession> ActiveHeads = new();
        private static HeadSession? _fallbackHead;
        private static readonly object LayoutLock = new();
        private static IntPtr _penDevice = IntPtr.Zero;
        private static IntPtr _vddHandle = IntPtr.Zero;
        private static readonly ConcurrentDictionary<NetworkStream, byte> CtrlStreams = new();
        private static readonly Channel<string> CtrlReplyChannel = Channel.CreateBounded<string>(
            new BoundedChannelOptions(256)
            {
                FullMode = BoundedChannelFullMode.DropOldest,
                SingleReader = true,
            });

        private static string _lastClipboardText = string.Empty;
        private static Thread? _staThread;
        private static SynchronizationContext? _uiSyncContext;
        private static NativeMethods.WinEventDelegate? _winEventProc;

        private static double _penNormX;
        private static double _penNormY;
        private static uint _penPressure;
        private static int _penTiltX;
        private static int _penTiltY;
        private static bool _penInRange;
        private static bool _penTipDown;
        private static bool _penBarrelDown;
        private static bool _prevPenInRange;
        private static bool _prevPenTipDown;

        private static int _vLeft, _vTop, _vWidth = 2560, _vHeight = 1440;
        private static readonly string[] ManagedAdobeApps =
        {
            "Photoshop", "Illustrator", "InDesign", "AfterFX", "Premiere",
            "Adobe Premiere Pro", "Lightroom", "MediaEncoder", "Adobe Media Encoder"
        };
        private static CancellationTokenSource? _scanCts;
        private static readonly object ScanLock = new();

        private static readonly NativeMethods.INPUT[] BatchInputBuf = new NativeMethods.INPUT[64];
        private static int _batchInputCount;

        private static void FlushBatchInput()
        {
            if (_batchInputCount != 0)
            {
                NativeMethods.SendInput((uint)_batchInputCount, BatchInputBuf, InputStructSize);
                _batchInputCount = 0;
            }
        }

        private static readonly NativeMethods.POINTER_TYPE_INFO[] SinglePenBuf = new NativeMethods.POINTER_TYPE_INFO[1];
        private static readonly int InputStructSize = Marshal.SizeOf<NativeMethods.INPUT>();
        private static CancellationTokenSource? _demoteCts;
        private static readonly object DemoteLock = new();
        private static long _lastComfyTrimTickMs;

        private sealed class ClipboardMessageWindow : NativeWindow, IDisposable
        {
            public ClipboardMessageWindow()
            {
                CreateHandle(new CreateParams { Caption = "SymbiontMessageWindow", Parent = new IntPtr(-3) });
                NativeMethods.AddClipboardFormatListener(Handle);
            }

            public void Dispose()
            {
                if (Handle != IntPtr.Zero)
                    DestroyHandle();
            }

            protected override void WndProc(ref Message m)
            {
                if (m.Msg == NativeMethods.WM_CLIPBOARDUPDATE && Clipboard.ContainsText())
                {
                    string text = Clipboard.GetText();
                    if (!string.IsNullOrEmpty(text) && text != _lastClipboardText)
                    {
                        _lastClipboardText = text;
                        SendControlReply("CLIPBOARD_HOST " + Convert.ToBase64String(Encoding.UTF8.GetBytes(text)));
                    }
                }
                base.WndProc(ref m);
            }
        }

        private static void SendSingleInput(in NativeMethods.INPUT inp)
        {
            BatchInputBuf[_batchInputCount++] = inp;
            if (_batchInputCount == BatchInputBuf.Length)
                FlushBatchInput();
        }

        private static void UpdateVirtualScreenMetrics()
        {
            _vLeft = NativeMethods.GetSystemMetrics(NativeMethods.SM_XVIRTUALSCREEN);
            _vTop = NativeMethods.GetSystemMetrics(NativeMethods.SM_YVIRTUALSCREEN);
            _vWidth = Math.Max(1, NativeMethods.GetSystemMetrics(NativeMethods.SM_CXVIRTUALSCREEN));
            _vHeight = Math.Max(1, NativeMethods.GetSystemMetrics(NativeMethods.SM_CYVIRTUALSCREEN));
        }

        private static void EnablePrivilege(string privilegeName)
        {
            if (!NativeMethods.OpenProcessToken(Process.GetCurrentProcess().Handle,
                NativeMethods.TOKEN_ADJUST_PRIVILEGES | NativeMethods.TOKEN_QUERY, out IntPtr token))
                return;
            try
            {
                if (NativeMethods.LookupPrivilegeValueW(null, privilegeName, out NativeMethods.LUID luid))
                {
                    var tp = new NativeMethods.TOKEN_PRIVILEGES { PrivilegeCount = 1, Luid = luid, Attributes = NativeMethods.SE_PRIVILEGE_ENABLED };
                    NativeMethods.AdjustTokenPrivileges(token, false, ref tp, 0, IntPtr.Zero, IntPtr.Zero);
                }
            }
            finally { NativeMethods.CloseHandle(token); }
        }

        private static IntPtr OpenGuesthouseDisplayControl()
        {
            Guid guid = NativeMethods.GUID_DEVINTERFACE_ZAKO_VDD_CONTROL;
            if (NativeMethods.CM_Get_Device_Interface_List_SizeW(out uint len, ref guid, null, 0) != 0 || len <= 1)
                return IntPtr.Zero;
            char[] buf = new char[len];
            if (NativeMethods.CM_Get_Device_Interface_ListW(ref guid, null, buf, len, 0) != 0)
                return IntPtr.Zero;
            string devPath = new string(buf).Split('\0')[0];
            return string.IsNullOrEmpty(devPath) ? IntPtr.Zero : NativeMethods.CreateFileW(devPath, 0xC0000000, 3, IntPtr.Zero, 3, 0, IntPtr.Zero);
        }

        private static bool SendVddCommand(string command)
        {
            if (_vddHandle == IntPtr.Zero || _vddHandle == new IntPtr(-1))
                _vddHandle = OpenGuesthouseDisplayControl();
            if (_vddHandle == IntPtr.Zero || _vddHandle == new IntPtr(-1))
                return false;

            byte[] payload = Encoding.Unicode.GetBytes(command + "\0");
            IntPtr ptr = Marshal.AllocHGlobal(payload.Length);
            try
            {
                Marshal.Copy(payload, 0, ptr, payload.Length);
                bool success = NativeMethods.DeviceIoControl(_vddHandle, NativeMethods.IOCTL_VDD_COMMAND, ptr, (uint)payload.Length, IntPtr.Zero, 0, out _, IntPtr.Zero);
                if (!success)
                {
                    NativeMethods.CloseHandle(_vddHandle);
                    _vddHandle = IntPtr.Zero;
                    return false;
                }
                return true;
            }
            finally { Marshal.FreeHGlobal(ptr); }
        }

        private static readonly int[] DpiSteps = { 100, 125, 150, 175, 200, 225, 250, 300, 350, 400, 450, 500 };
        private static int _desiredScalePercent;
        private static bool TryGetPrimaryDisplayPath(out NativeMethods.DISPLAYCONFIG_PATH_INFO path) { path = default; if (NativeMethods.GetDisplayConfigBufferSizes(2, out uint np, out uint nm) != 0 || np == 0) return false; var paths = new NativeMethods.DISPLAYCONFIG_PATH_INFO[np]; var modes = new NativeMethods.DISPLAYCONFIG_MODE_INFO[nm]; if (NativeMethods.QueryDisplayConfig(2, ref np, paths, ref nm, modes, IntPtr.Zero) != 0 || np == 0) return false; path = paths[0]; return true; }
        private static int GetCurrentScalePercent() { IntPtr mon = NativeMethods.MonitorFromWindow(IntPtr.Zero, 1); if (mon != IntPtr.Zero && NativeMethods.GetDpiForMonitor(mon, 0, out uint dpiX, out _) == 0 && dpiX > 0) return (int)Math.Round(dpiX * 100.0 / 96.0); return 100; }
        private static bool SetLiveDpiScale(int percent) { int targetIdx = Array.IndexOf(DpiSteps, percent); if (targetIdx < 0 || !TryGetPrimaryDisplayPath(out var path)) return false; int curIdx = Array.IndexOf(DpiSteps, GetCurrentScalePercent()); if (curIdx < 0) return false; if (DpiSteps[curIdx] == percent) { _desiredScalePercent = percent; return true; } var get = new NativeMethods.DISPLAYCONFIG_SOURCE_DPI_SCALE_GET { header = new NativeMethods.DISPLAYCONFIG_DEVICE_INFO_HEADER { type = -3, size = Marshal.SizeOf<NativeMethods.DISPLAYCONFIG_SOURCE_DPI_SCALE_GET>(), adapterId = path.sourceInfo.adapterId, id = path.sourceInfo.id } }; if (NativeMethods.DisplayConfigGetDeviceInfo(ref get) != 0) return false; int recIdx = curIdx - get.curScaleRel; int rel = targetIdx - recIdx; if (rel < get.minScaleRel || rel > get.maxScaleRel) return false; var set = new NativeMethods.DISPLAYCONFIG_SOURCE_DPI_SCALE_SET { header = new NativeMethods.DISPLAYCONFIG_DEVICE_INFO_HEADER { type = -4, size = Marshal.SizeOf<NativeMethods.DISPLAYCONFIG_SOURCE_DPI_SCALE_SET>(), adapterId = path.sourceInfo.adapterId, id = path.sourceInfo.id }, scaleRel = rel }; if (NativeMethods.DisplayConfigSetDeviceInfo(ref set) == 0) { _desiredScalePercent = percent; return true; } return false; }
        private static bool GiveFocusSafe(IntPtr hwnd) { if (hwnd == IntPtr.Zero || !NativeMethods.IsWindow(hwnd) || NativeMethods.IsHungAppWindow(hwnd)) return false; if (NativeMethods.IsIconic(hwnd)) NativeMethods.ShowWindow(hwnd, NativeMethods.SW_RESTORE); IntPtr fg = NativeMethods.GetForegroundWindow(); uint fgThread = (fg != IntPtr.Zero && !NativeMethods.IsHungAppWindow(fg)) ? NativeMethods.GetWindowThreadProcessId(fg, out _) : 0; uint myThread = NativeMethods.GetCurrentThreadId(); bool attached = fgThread != 0 && fgThread != myThread && NativeMethods.AttachThreadInput(myThread, fgThread, true); try { NativeMethods.BringWindowToTop(hwnd); return NativeMethods.SetForegroundWindow(hwnd); } finally { if (attached) NativeMethods.AttachThreadInput(myThread, fgThread, false); } }
        private static string? FindPrimaryGuesthouseDisplay() { string? fallback = null; int ddSize = Marshal.SizeOf<NativeMethods.DISPLAY_DEVICEW>(); var dd = new NativeMethods.DISPLAY_DEVICEW { cb = ddSize }; for (uint i = 0; NativeMethods.EnumDisplayDevicesW(null, i, ref dd, 0); i++) { if ((dd.StateFlags & 0x1) != 0) { var mon = new NativeMethods.DISPLAY_DEVICEW { cb = ddSize }; for (uint j = 0; NativeMethods.EnumDisplayDevicesW(dd.DeviceName, j, ref mon, 0); j++) { if (!string.IsNullOrEmpty(mon.DeviceID) && mon.DeviceID.StartsWith(@"MONITOR\GHS0001\", StringComparison.OrdinalIgnoreCase)) return dd.DeviceName; mon.cb = ddSize; } if (fallback == null && (dd.DeviceString.Contains("Guesthouse", StringComparison.OrdinalIgnoreCase) || dd.DeviceString.Contains("RDPUDD", StringComparison.OrdinalIgnoreCase))) fallback = dd.DeviceName; } dd.cb = ddSize; } return fallback; }

        private static void RecalculateVirtualLayout()
        {
            lock (LayoutLock)
            {
                var ordered = ActiveHeads.Values.OrderBy(h => h.DisplayId).ToList();
                _fallbackHead = ordered.FirstOrDefault();
                int totalW = 0;
                int maxH = 1440;

                if (ordered.Count > 0)
                {
                    maxH = ordered.Max(h => h.Height);
                    foreach (var head in ordered)
                    {
                        head.OffsetX = totalW;
                        head.OffsetY = 0;
                        totalW += head.Width;
                    }
                }
                else
                {
                    totalW = 2560;
                    maxH = 1440;
                }

                totalW = Math.Max(640, totalW & ~3);
                maxH = Math.Max(480, maxH & ~3);

                var dm = new NativeMethods.DEVMODEW { dmSize = (ushort)Marshal.SizeOf(typeof(NativeMethods.DEVMODEW)) };
                string? currentDev = FindPrimaryGuesthouseDisplay();
                bool modeAlreadyActive =
                    currentDev != null &&
                    NativeMethods.EnumDisplaySettingsW(currentDev, NativeMethods.ENUM_CURRENT_SETTINGS, ref dm) &&
                    dm.dmPositionX == 0 && dm.dmPositionY == 0 &&
                    dm.dmPelsWidth == (uint)totalW && dm.dmPelsHeight == (uint)maxH &&
                    dm.dmDisplayFrequency == 120;

                if (!modeAlreadyActive)
                {
                    string targetMode = $"{totalW}x{maxH}x120";
                    bool modeAdded = false;
                    if (!StagedModes.Contains(targetMode))
                    {
                        if (StagedModes.Count >= 96) StagedModes.RemoveAt(1);
                        StagedModes.Add(targetMode);
                        modeAdded = true;
                    }
                    if (!_modesPushed || modeAdded)
                    {
                        if (SendVddCommand("SETMODES " + string.Join(",", StagedModes)))
                            _modesPushed = true;
                    }

                    for (int attempt = 0; attempt < 40; attempt++)
                    {
                        string? displayDev = FindPrimaryGuesthouseDisplay();
                        if (displayDev != null && NativeMethods.EnumDisplaySettingsW(displayDev, NativeMethods.ENUM_CURRENT_SETTINGS, ref dm))
                        {
                            if (dm.dmPositionX == 0 && dm.dmPositionY == 0 &&
                                dm.dmPelsWidth == (uint)totalW && dm.dmPelsHeight == (uint)maxH &&
                                dm.dmDisplayFrequency == 120)
                                break;
                            dm.dmPositionX = 0;
                            dm.dmPositionY = 0;
                            dm.dmPelsWidth = (uint)totalW;
                            dm.dmPelsHeight = (uint)maxH;
                            dm.dmDisplayFrequency = 120;
                            dm.dmFields = 0x00000020 | 0x00080000 | 0x00100000 | 0x00400000;
                            if (NativeMethods.ChangeDisplaySettingsExW(displayDev, ref dm, IntPtr.Zero, 0x00000001, IntPtr.Zero) == 0)
                                break;
                        }
                        Thread.Sleep(50);
                    }
                }

                foreach (var head in ordered)
                {
                    if (head.Hwnd != IntPtr.Zero && NativeMethods.IsWindow(head.Hwnd) && !NativeMethods.IsHungAppWindow(head.Hwnd))
                    {
                        if (NativeMethods.IsIconic(head.Hwnd) || NativeMethods.IsZoomed(head.Hwnd))
                            NativeMethods.ShowWindow(head.Hwnd, NativeMethods.SW_RESTORE);
                        if (head.DisplayId != 0)
                        {
                            uint curStyle = (uint)NativeMethods.GetWindowLongW(head.Hwnd, NativeMethods.GWL_STYLE);
                            uint targetStyle = (curStyle & ~0x00CF0000u) | NativeMethods.WS_POPUP | NativeMethods.WS_VISIBLE;
                            if (curStyle != targetStyle)
                                NativeMethods.SetWindowLongW(head.Hwnd, NativeMethods.GWL_STYLE, targetStyle);
                        }
                        NativeMethods.SetWindowPos(head.Hwnd, IntPtr.Zero, head.OffsetX, 0, head.Width, head.Height,
                            NativeMethods.SWP_SHOWWINDOW | NativeMethods.SWP_FRAMECHANGED);
                    }
                }
                if (_desiredScalePercent > 0 && GetCurrentScalePercent() != _desiredScalePercent) SetLiveDpiScale(_desiredScalePercent);
                UpdateVirtualScreenMetrics();
            }
        }

        public static async Task Main(string[] args)
        {
            Console.WriteLine($"[SymbiontGuestCore] Inicializálás (AF_VSOCK={(int)VSockEndPoint.AfVsock} + GuesthouseDisplay + ComfyUI 8188 Proxy)...");

            EnablePrivilege("SeProfileSingleProcessPrivilege");
            EnablePrivilege("SeShutdownPrivilege");

            _penDevice = NativeMethods.CreateSyntheticPointerDevice(
                NativeMethods.PT_PEN, 1, NativeMethods.POINTER_FEEDBACK_NONE);

            _vddHandle = OpenGuesthouseDisplayControl();
            if (_vddHandle != IntPtr.Zero && _vddHandle != new IntPtr(-1))
                _modesPushed = SendVddCommand("SETMODES " + string.Join(",", StagedModes));
            UpdateVirtualScreenMetrics();

            AppDomain.CurrentDomain.ProcessExit += (_, _) =>
            {
                if (_penDevice != IntPtr.Zero)
                {
                    NativeMethods.DestroySyntheticPointerDevice(_penDevice);
                    _penDevice = IntPtr.Zero;
                }
                if (_vddHandle != IntPtr.Zero && _vddHandle != new IntPtr(-1))
                {
                    NativeMethods.CloseHandle(_vddHandle);
                    _vddHandle = IntPtr.Zero;
                }
            };

            StartWin32MessageLoopThread();

            using var cts = new CancellationTokenSource();
            await Task.WhenAll(
                Task.Run(() => RunControlReplyWriterAsync(cts.Token)),
                Task.Run(() => RunAppDiscoveryWatcherAsync(cts.Token)),
                Task.Run(() => Run64HzMemoryTelemetryAsync(cts.Token)),
                Task.Run(() => RunHostControlServerAsync(cts.Token)),
                Task.Run(() => RunInputForwardingServerAsync(cts.Token)),
                Task.Run(() => RunComfyVsockProxyAsync(cts.Token))
            );
        }

        private static void MaybeTrimBeforeComfyRequest()
        {
            long nowMs = Environment.TickCount64;
            long lastMs = Volatile.Read(ref _lastComfyTrimTickMs);
            if (nowMs - lastMs < 10_000) return;
            if (Interlocked.CompareExchange(ref _lastComfyTrimTickMs, nowMs, lastMs) != lastMs) return;

            NativeMethods.TrimDxgiMemory();

            int cmdFlushModified = 3, cmdPurgeStandby = 4;
            NativeMethods.NtSetSystemInformation(80, ref cmdFlushModified, sizeof(int));
            NativeMethods.NtSetSystemInformation(80, ref cmdPurgeStandby, sizeof(int));

            IntPtr fgHwnd = NativeMethods.GetForegroundWindow();
            uint fgPid = 0;
            if (fgHwnd != IntPtr.Zero)
                NativeMethods.GetWindowThreadProcessId(fgHwnd, out fgPid);

            foreach (string appName in ManagedAdobeApps)
            {
                foreach (var proc in Process.GetProcessesByName(appName))
                {
                    using (proc)
                    {
                        if (proc.Id == fgPid) continue;
                        try { SetProcessMemoryPriority(proc, NativeMethods.MEMORY_PRIORITY_VERY_LOW); }
                        catch { }
                    }
                }
            }
        }

        private static async Task RunComfyVsockProxyAsync(CancellationToken ct)
        {
            int listenPort = int.TryParse(Environment.GetEnvironmentVariable("SYMBIONT_TEST_COMFY_LISTEN_PORT"), out int lp) && lp > 0 ? lp : 8188;
            var listener = new TcpListener(IPAddress.Loopback, listenPort);
            listener.Start(16);
            using var reg = ct.Register(() => { try { listener.Stop(); } catch { } });

            while (!ct.IsCancellationRequested)
            {
                try
                {
                    TcpClient tcpClient = await listener.AcceptTcpClientAsync(ct);
                    tcpClient.NoDelay = true;
                    MaybeTrimBeforeComfyRequest();
                    _ = Task.Run(() => ForwardComfyConnectionAsync(tcpClient, ct), ct);
                }
                catch (OperationCanceledException) { break; }
                catch { await Task.Delay(100, ct); }
            }
        }

        private static async Task ForwardComfyConnectionAsync(TcpClient tcpClient, CancellationToken ct)
        {
            using (tcpClient)
            {
                try
                {
                    Stream upstreamStream;
                    Socket? vsock = null;
                    if (int.TryParse(Environment.GetEnvironmentVariable("SYMBIONT_TEST_COMFY_TCP_PORT"), out int upPort) && upPort > 0)
                    {
                        var upTcp = new TcpClient();
                        await upTcp.ConnectAsync(IPAddress.Loopback, upPort, ct);
                        upTcp.NoDelay = true;
                        upstreamStream = upTcp.GetStream();
                    }
                    else
                    {
                        vsock = new Socket(VSockEndPoint.AfVsock, SocketType.Stream, ProtocolType.Unspecified);
                        await vsock.ConnectAsync(new VSockEndPoint(VSockEndPoint.VmaddrCidHost, 8188), ct);
                        upstreamStream = new NetworkStream(vsock, ownsSocket: false);
                    }
                    using var _vsockGuard = vsock;

                    using var tcpStream = tcpClient.GetStream();
                    using var _upGuard = upstreamStream;
                    using var linkedCts = CancellationTokenSource.CreateLinkedTokenSource(ct);

                    await Task.WhenAll(
                        PumpStreamAsync(tcpStream, upstreamStream, linkedCts),
                        PumpStreamAsync(upstreamStream, tcpStream, linkedCts)
                    );
                }
                catch { }
            }
        }

        private static async Task PumpStreamAsync(Stream src, Stream dst, CancellationTokenSource linkedCts)
        {
            try
            {
                await src.CopyToAsync(dst, 65536, linkedCts.Token);
            }
            catch { }
            finally
            {
                try { linkedCts.Cancel(); } catch { }
            }
        }

        private static (ushort scanCode, bool isExtended) TranslateEvdevToWinScanCode(ushort evdev) => evdev switch
        {
            96 => (0x1C, true), 97 => (0x1D, true), 98 => (0x35, true), 99 => (0x37, true),
            100 => (0x38, true), 102 => (0x47, true), 103 => (0x48, true), 104 => (0x49, true),
            105 => (0x4B, true), 106 => (0x4D, true), 107 => (0x4F, true), 108 => (0x50, true),
            109 => (0x51, true), 110 => (0x52, true), 111 => (0x53, true), 125 => (0x5B, true),
            126 => (0x5C, true), 127 => (0x5D, true), _ => evdev is >= 1 and <= 0x58 ? (evdev, false) : ((ushort)0, false)
        };

        private static async Task Run64HzMemoryTelemetryAsync(CancellationToken ct)
        {
            ulong lastReportedFreeBytes = 0;
            long lastReportTickMs = 0;
            var memStatus = new NativeMethods.MEMORYSTATUSEX { dwLength = (uint)Marshal.SizeOf<NativeMethods.MEMORYSTATUSEX>() };
            byte[] freeBytesBuf = new byte[8];

            Socket? vsock = null;
            var activePeriod = TimeSpan.FromMilliseconds(15.625);
            var idlePeriod = TimeSpan.FromMilliseconds(250);
            using var timer = new PeriodicTimer(idlePeriod);

            try
            {
                while (await timer.WaitForNextTickAsync(ct))
                {
                    var desiredPeriod = !ActiveHeads.IsEmpty ? activePeriod : idlePeriod;
                    if (timer.Period != desiredPeriod)
                    {
                        timer.Period = desiredPeriod;
                    }

                    if (!NativeMethods.GlobalMemoryStatusEx(ref memStatus))
                        continue;

                    ulong currentFree = memStatus.ullAvailPhys;
                    ulong diff = currentFree >= lastReportedFreeBytes
                        ? currentFree - lastReportedFreeBytes
                        : lastReportedFreeBytes - currentFree;
                    ulong threshold = currentFree < 1610612736UL ? 4194304UL : 16777216UL;
                    long nowMs = Environment.TickCount64;

                    if (lastReportedFreeBytes == 0 || diff >= threshold || (nowMs - lastReportTickMs) >= 250)
                    {
                        try
                        {
                            if (vsock == null || !vsock.Connected)
                            {
                                vsock?.Dispose();
                                vsock = await ConnectTransportClientAsync(VSockEndPoint.VmaddrCidHost, 5003, "SYMBIONT_TEST_MEM_TCP_PORT", ct);
                            }
                            BinaryPrimitives.WriteUInt64LittleEndian(freeBytesBuf, currentFree);
                            await vsock.SendAsync(freeBytesBuf, SocketFlags.None, ct);
                            lastReportedFreeBytes = currentFree;
                            lastReportTickMs = nowMs;
                        }
                        catch
                        {
                            vsock?.Dispose();
                            vsock = null;
                        }
                    }
                }
            }
            finally
            {
                vsock?.Dispose();
            }
        }

        private static async Task RunControlReplyWriterAsync(CancellationToken ct)
        {
            await foreach (string message in CtrlReplyChannel.Reader.ReadAllAsync(ct))
            {
                byte[] data = Encoding.UTF8.GetBytes(message.Trim() + "\n");
                foreach (var stream in CtrlStreams.Keys)
                {
                    try
                    {
                        using var writeCts = CancellationTokenSource.CreateLinkedTokenSource(ct);
                        writeCts.CancelAfter(500);
                        await stream.WriteAsync(data, writeCts.Token);
                        await stream.FlushAsync(writeCts.Token);
                    }
                    catch
                    {
                        CtrlStreams.TryRemove(stream, out _);
                    }
                }
            }
        }

        private static Socket CreateTransportListener(uint vsockPort, string testEnvVar)
        {
            string? tcpEnv = Environment.GetEnvironmentVariable(testEnvVar);
            if (!string.IsNullOrEmpty(tcpEnv) && int.TryParse(tcpEnv, out int tcpPort) && tcpPort > 0)
            {
                var tcpListener = new Socket(AddressFamily.InterNetwork, SocketType.Stream, ProtocolType.Tcp);
                tcpListener.SetSocketOption(SocketOptionLevel.Socket, SocketOptionName.ReuseAddress, true);
                tcpListener.Bind(new System.Net.IPEndPoint(System.Net.IPAddress.Loopback, tcpPort));
                tcpListener.Listen(8);
                return tcpListener;
            }
            var listener = new Socket(VSockEndPoint.AfVsock, SocketType.Stream, ProtocolType.Unspecified);
            listener.Bind(new VSockEndPoint(VSockEndPoint.VmaddrCidAny, vsockPort));
            listener.Listen(8);
            return listener;
        }

        private static async Task<Socket> ConnectTransportClientAsync(uint vsockCid, uint vsockPort, string testEnvVar, CancellationToken ct)
        {
            string? tcpEnv = Environment.GetEnvironmentVariable(testEnvVar);
            if (!string.IsNullOrEmpty(tcpEnv) && int.TryParse(tcpEnv, out int tcpPort) && tcpPort > 0)
            {
                var tcpSock = new Socket(AddressFamily.InterNetwork, SocketType.Stream, ProtocolType.Tcp);
                await tcpSock.ConnectAsync(new System.Net.IPEndPoint(System.Net.IPAddress.Loopback, tcpPort), ct);
                return tcpSock;
            }
            var vsock = new Socket(VSockEndPoint.AfVsock, SocketType.Stream, ProtocolType.Unspecified);
            await vsock.ConnectAsync(new VSockEndPoint(vsockCid, vsockPort), ct);
            return vsock;
        }

        private static async Task RunHostControlServerAsync(CancellationToken ct)
        {
            using var listener = CreateTransportListener(5002, "SYMBIONT_TEST_CTRL_TCP_PORT");

            while (!ct.IsCancellationRequested)
            {
                try
                {
                    var client = await listener.AcceptAsync(ct);
                    _ = Task.Run(() => HandleHostControlClientAsync(client, ct), ct);
                }
                catch { await Task.Delay(250, ct); }
            }
        }

        private static async Task HandleHostControlClientAsync(Socket client, CancellationToken ct)
        {
            using (client)
            using (var stream = new NetworkStream(client, ownsSocket: false))
            using (var reader = new StreamReader(stream, Encoding.UTF8))
            {
                CtrlStreams[stream] = 0;
                try
                {
                    while (!ct.IsCancellationRequested)
                    {
                        string? line = await reader.ReadLineAsync(ct);
                        if (line == null) break;

                        var parts = line.Trim().Split(' ', StringSplitOptions.RemoveEmptyEntries);
                        if (parts.Length == 0) continue;

                        switch (parts[0])
                        {
                            case "SPAWN_HEAD":
                                if (parts.Length >= 5 &&
                                    uint.TryParse(parts[1], out uint id) &&
                                    int.TryParse(parts[2], out int w) &&
                                    int.TryParse(parts[3], out int h))
                                {
                                    string exePath = string.Join(' ', parts[4..]);
                                    _ = Task.Run(() => SpawnDynamicHeadAsync(id, w, h, exePath), ct);
                                }
                                break;

                            case "SYNC_HEADS":
                                RecalculateVirtualLayout();
                                var syncLines = ActiveHeads.Values
                                    .Where(h => h.DisplayId != 0)
                                    .OrderBy(h => h.DisplayId)
                                    .Select(h =>
                                    {
                                        (string appId, string title) = h.DisplayId switch
                                        {
                                            1 => ("adobe-photoshop", "Adobe Photoshop (Symbiont)"),
                                            2 => ("adobe-illustrator", "Adobe Illustrator (Symbiont)"),
                                            3 => ("adobe-indesign", "Adobe InDesign (Symbiont)"),
                                            _ => ($"symbiont-display-{h.DisplayId}", $"Symbiont Container (Display {h.DisplayId})")
                                        };
                                        return $"OPEN_HEAD {h.DisplayId} {h.Width} {h.Height} {appId} {title}";
                                    })
                                    .ToList();
                                if (syncLines.Count > 0)
                                    SendControlReply(string.Join("\n", syncLines));
                                break;

                            case "HOLLOW_TILE":
                            case "PREPARE_S4":
                                PerformFullOffloadToHost();
                                break;

                            case "SLEEP_S3":
                                NativeMethods.SetSuspendState(false, true, false);
                                break;

                            case "SET_SCALE":
                            if (parts.Length >= 2 && int.TryParse(parts[1], out int pct)) SetLiveDpiScale(pct);
                            break;
                        case "FOCUS_HEAD":
                            if (parts.Length >= 2 && uint.TryParse(parts[1], out uint fid) && ActiveHeads.TryGetValue(fid, out var fh)) GiveFocusSafe(fh.Hwnd);
                            break;
                        case "HIBERNATE_NOW":
                                NativeMethods.SetSuspendState(true, true, false);
                                break;
                        case "WAKE_ACTIVE":
                                RecalculateVirtualLayout();
                                break;
                        }
                    }
                }
                catch { }
                finally
                {
                    CtrlStreams.TryRemove(stream, out _);
                }
            }
        }

        private static async Task SpawnDynamicHeadAsync(uint displayId, int width, int height, string exePath)
        {
            if (displayId != 0) ActiveHeads.TryRemove(0, out _);
            var session = new HeadSession { DisplayId = displayId, Width = width, Height = height };
            ActiveHeads[displayId] = session;
            RecalculateVirtualLayout();
            try
            {
                session.AppProcess = Process.Start(new ProcessStartInfo(exePath) { UseShellExecute = true });

                string targetProcName = Path.GetFileNameWithoutExtension(exePath);
                for (int i = 0; i < 400; i++)
                {
                    if (session.Hwnd != IntPtr.Zero && NativeMethods.IsWindow(session.Hwnd))
                        break;

                    Process? targetProc = session.AppProcess;
                    if (targetProc == null || targetProc.HasExited)
                    {
                        targetProc = Process.GetProcessesByName(targetProcName)
                            .FirstOrDefault(p => p.MainWindowHandle != IntPtr.Zero);
                        if (targetProc != null) session.AppProcess = targetProc;
                    }
                    else
                    {
                        targetProc.Refresh();
                    }

                    if (targetProc != null && targetProc.MainWindowHandle != IntPtr.Zero &&
                        NativeMethods.IsWindowVisible(targetProc.MainWindowHandle) &&
                        NativeMethods.GetWindowRect(targetProc.MainWindowHandle, out var rect) &&
                        (rect.Right - rect.Left) >= 600 && (rect.Bottom - rect.Top) >= 400)
                    {
                        uint exStyle = (uint)NativeMethods.GetWindowLongW(targetProc.MainWindowHandle, NativeMethods.GWL_EXSTYLE);
                        if ((exStyle & NativeMethods.WS_EX_TOOLWINDOW) == 0)
                        {
                            session.Hwnd = targetProc.MainWindowHandle;
                            RecalculateVirtualLayout();
                            await Task.Delay(1500);
                            if (NativeMethods.IsWindow(session.Hwnd) && NativeMethods.IsWindowVisible(session.Hwnd))
                            {
                                break;
                            }
                            session.Hwnd = IntPtr.Zero;
                        }
                    }
                    await Task.Delay(50);
                }

                if ((session.AppProcess == null || session.AppProcess.HasExited) &&
                    session.Hwnd != IntPtr.Zero && NativeMethods.IsWindow(session.Hwnd))
                {
                    NativeMethods.GetWindowThreadProcessId(session.Hwnd, out uint realPid);
                    if (realPid != 0)
                        try { session.AppProcess = Process.GetProcessById((int)realPid); } catch { }
                }
                if (session.AppProcess != null && !session.AppProcess.HasExited)
                {
                    await session.AppProcess.WaitForExitAsync();
                    session.AppProcess.Dispose();
                }
            }
            catch { }
            finally
            {
                DetachDynamicHead(displayId, session);
            }
        }

        private static void SendControlReply(string message)
        {
            CtrlReplyChannel.Writer.TryWrite(message);
        }

        private static void RequestCloseHead(uint displayId)
        {
            if (displayId == 0 && ActiveHeads.TryRemove(0, out _)) RecalculateVirtualLayout();
            if (displayId == 0) return;
            if (ActiveHeads.TryGetValue(displayId, out var session))
            {
                if ((DateTime.UtcNow - session.LastCloseRequestUtc).TotalSeconds < 5.0)
                {
                    try { session.AppProcess?.Kill(); } catch { }
                }
                else
                {
                    session.LastCloseRequestUtc = DateTime.UtcNow;
                    try { session.AppProcess?.CloseMainWindow(); } catch { }
                }
            }
        }

        private static void DetachDynamicHead(uint displayId, HeadSession? expectedSession = null)
        {
            if (expectedSession != null)
            {
                if (!ActiveHeads.TryGetValue(displayId, out var current) || !ReferenceEquals(current, expectedSession))
                    return;
            }
            if (ActiveHeads.TryRemove(displayId, out var session))
            {
                try { session.AppProcess?.CloseMainWindow(); } catch { }
            }
            RecalculateVirtualLayout();
            SendControlReply($"CLOSE_HEAD {displayId}");
        }

        private static void SetProcessMemoryPriority(Process proc, uint priority)
        {
            var prioInfo = new NativeMethods.MEMORY_PRIORITY_INFORMATION { MemoryPriority = priority };
            NativeMethods.SetProcessInformation(proc.Handle, NativeMethods.ProcessMemoryPriority, ref prioInfo, Marshal.SizeOf(prioInfo));
        }

        private static void PerformFullOffloadToHost()
        {
            int cmdFlushModified = 3, cmdPurgeStandby = 4;
            NativeMethods.NtSetSystemInformation(80, ref cmdFlushModified, sizeof(int));
            NativeMethods.NtSetSystemInformation(80, ref cmdPurgeStandby, sizeof(int));

            foreach (string appName in ManagedAdobeApps)
            {
                foreach (var proc in Process.GetProcessesByName(appName))
                {
                    using (proc)
                    {
                        try
                        {
                            SetProcessMemoryPriority(proc, NativeMethods.MEMORY_PRIORITY_VERY_LOW);
                            NativeMethods.EmptyWorkingSet(proc.Handle);
                        }
                        catch { }
                    }
                }
            }
            try { NativeMethods.EmptyWorkingSet(Process.GetCurrentProcess().Handle); } catch { }
            NativeMethods.TrimDxgiMemory();
        }

        private static async Task RunInputForwardingServerAsync(CancellationToken ct)
        {
            int packetSize = Marshal.SizeOf<InputPacket>();
            byte[] headerBuf = new byte[packetSize];

            using var listener = CreateTransportListener(5001, "SYMBIONT_TEST_INPUT_TCP_PORT");

            while (!ct.IsCancellationRequested)
            {
                try
                {
                    using var client = await listener.AcceptAsync(ct);
                    using var stream = new NetworkStream(client, ownsSocket: false);

                    while (!ct.IsCancellationRequested)
                    {
                        int read = 0;
                        while (read < packetSize)
                        {
                            int n = await stream.ReadAsync(headerBuf.AsMemory(read, packetSize - read), ct);
                            if (n == 0) throw new EndOfStreamException();
                            read += n;
                        }

                        InputPacket pkt = MemoryMarshal.Read<InputPacket>(headerBuf);

                        byte[]? payload = null;
                        if (pkt.EventType == (byte)InputEventType.DragDropPath ||
                            pkt.EventType == (byte)InputEventType.ClipboardSync)
                        {
                            if (pkt.Value < 0 || pkt.Value >= 1048576)
                                throw new InvalidDataException($"Oversized payload: {pkt.Value}");
                        }
                        if ((pkt.EventType == (byte)InputEventType.DragDropPath ||
                             pkt.EventType == (byte)InputEventType.ClipboardSync) && pkt.Value > 0)
                        {
                            payload = new byte[pkt.Value];
                            int pRead = 0;
                            while (pRead < pkt.Value)
                            {
                                int n = await stream.ReadAsync(payload.AsMemory(pRead, pkt.Value - pRead), ct);
                                if (n == 0) throw new EndOfStreamException();
                                pRead += n;
                            }
                        }

                        DispatchInputPacket(pkt, payload);

                        if (client.Available == 0)
                            FlushBatchInput();
                    }
                }
                catch { await Task.Delay(100, ct); }
            }
        }

        private static void DispatchInputPacket(in InputPacket pkt, byte[]? payload)
        {
            if (!ActiveHeads.TryGetValue(pkt.DisplayId, out var head))
            {
                head = _fallbackHead
                    ?? new HeadSession { DisplayId = 0, OffsetX = 0, OffsetY = 0, Width = _vWidth, Height = _vHeight };
            }

            switch ((InputEventType)pkt.EventType)
            {
                case InputEventType.MouseMoveAbs:
                {
                    int absX = head.OffsetX + (int)(Math.Clamp(pkt.X, 0.0, 1.0) * Math.Max(1, head.Width - 1));
                    int absY = head.OffsetY + (int)(Math.Clamp(pkt.Y, 0.0, 1.0) * Math.Max(1, head.Height - 1));
                    int spanW = Math.Max(1, _vWidth - 1);
                    int spanH = Math.Max(1, _vHeight - 1);

                    var inp = new NativeMethods.INPUT
                    {
                        type = 0,
                        U = new NativeMethods.InputUnion
                        {
                            mi = new NativeMethods.MOUSEINPUT
                            {
                                dx = (int)(((long)(absX - _vLeft) * 65535L + (spanW / 2)) / spanW),
                                dy = (int)(((long)(absY - _vTop) * 65535L + (spanH / 2)) / spanH),
                                dwFlags = 0x0001 | 0x4000 | 0x8000
                            }
                        }
                    };
                    SendSingleInput(inp);
                    break;
                }

                case InputEventType.MouseMoveRel:
                {
                    var inp = new NativeMethods.INPUT
                    {
                        type = 0,
                        U = new NativeMethods.InputUnion { mi = new NativeMethods.MOUSEINPUT { dx = (int)Math.Round(pkt.X), dy = (int)Math.Round(pkt.Y), dwFlags = 0x0001 } }
                    };
                    SendSingleInput(inp);
                    break;
                }

                case InputEventType.MouseButton:
                {
                    (uint flag, uint data) = (pkt.Code, pkt.Value) switch
                    {
                        (0x110, 1) => (0x0002u, 0u), (0x110, 0) => (0x0004u, 0u),
                        (0x111, 1) => (0x0008u, 0u), (0x111, 0) => (0x0010u, 0u),
                        (0x112, 1) => (0x0020u, 0u), (0x112, 0) => (0x0040u, 0u),
                        (0x113, 1) => (0x0080u, 1u), (0x113, 0) => (0x0100u, 1u),
                        (0x114, 1) => (0x0080u, 2u), (0x114, 0) => (0x0100u, 2u),
                        _ => (0u, 0u)
                    };
                    if (flag != 0)
                    {
                        var inp = new NativeMethods.INPUT { type = 0, U = new NativeMethods.InputUnion { mi = new NativeMethods.MOUSEINPUT { mouseData = data, dwFlags = flag } } };
                        SendSingleInput(inp);
                    }
                    break;
                }

                case InputEventType.MouseScroll:
                {
                    if (Math.Abs(pkt.Y) > 0.001)
                    {
                        var inp = new NativeMethods.INPUT { type = 0, U = new NativeMethods.InputUnion { mi = new NativeMethods.MOUSEINPUT { mouseData = (uint)(-(int)Math.Round(pkt.Y)), dwFlags = 0x0800 } } };
                        SendSingleInput(inp);
                    }
                    if (Math.Abs(pkt.X) > 0.001)
                    {
                        var inpH = new NativeMethods.INPUT { type = 0, U = new NativeMethods.InputUnion { mi = new NativeMethods.MOUSEINPUT { mouseData = (uint)((int)Math.Round(pkt.X)), dwFlags = 0x01000 } } };
                        SendSingleInput(inpH);
                    }
                    break;
                }

                case InputEventType.KeyboardKey:
                {
                    var (scanCode, isExtended) = TranslateEvdevToWinScanCode(pkt.Code);
                    if (scanCode == 0) break;
                    uint flags = 0x0008 | (isExtended ? 0x0001u : 0u) | (pkt.Value == 0 ? 0x0002u : 0u);
                    var inp = new NativeMethods.INPUT { type = 1, U = new NativeMethods.InputUnion { ki = new NativeMethods.KEYBDINPUT { wScan = scanCode, dwFlags = flags } } };
                    SendSingleInput(inp);
                    break;
                }

                case InputEventType.TabletFrame:
                    _penInRange = (pkt.Flags & 0x01) != 0;
                    _penTipDown = (pkt.Flags & 0x04) != 0;
                    _penBarrelDown = (pkt.Flags & 0x08) != 0;
                    _penNormX = pkt.X;
                    _penNormY = pkt.Y;
                    _penPressure = (uint)Math.Clamp(pkt.Pressure * 1024.0, 0, 1024);
                    _penTiltX = (int)Math.Clamp(pkt.TiltX, -90, 90);
                    _penTiltY = (int)Math.Clamp(pkt.TiltY, -90, 90);

                    FlushBatchInput();
                    InjectPenFrame(head, (pkt.Flags & 0x02) != 0);
                    break;

                case InputEventType.DisplayResize:
                    if (pkt.DisplayId == 0 && ActiveHeads.IsEmpty)
                    {
                        ActiveHeads[0] = new HeadSession { DisplayId = 0, Width = Math.Max(64, (int)pkt.X & ~3), Height = Math.Max(64, (int)pkt.Y & ~3) };
                        RecalculateVirtualLayout();
                    }
                    else if (ActiveHeads.TryGetValue(pkt.DisplayId, out var resizeHead))
                    {
                        resizeHead.Width = Math.Max(64, (int)pkt.X & ~3);
                        resizeHead.Height = Math.Max(64, (int)pkt.Y & ~3);
                        RecalculateVirtualLayout();
                    }
                    break;

                case InputEventType.DragDropPath when payload != null:
                    FlushBatchInput();
                    InjectDropFiles(
                        Encoding.UTF8.GetString(payload),
                        head.OffsetX + (int)(Math.Clamp(pkt.X, 0.0, 1.0) * Math.Max(1, head.Width - 1)),
                        head.OffsetY + (int)(Math.Clamp(pkt.Y, 0.0, 1.0) * Math.Max(1, head.Height - 1)));
                    break;

                case InputEventType.ClipboardSync when payload != null:
                {
                    string text = Encoding.UTF8.GetString(payload);
                    _lastClipboardText = text;
                    _uiSyncContext?.Post(_ =>
                    {
                        try { Clipboard.SetDataObject(text, true, 5, 20); } catch { }
                    }, null);
                    break;
                }

                case InputEventType.DisplayClose:
                    RequestCloseHead(pkt.Code);
                    break;
            }
        }

        private static void InjectPenFrame(HeadSession head, bool isEraser)
        {
            if (_penDevice == IntPtr.Zero) return;
            if (!_penInRange && !_prevPenInRange && !_prevPenTipDown) return;

            int px = head.OffsetX + (int)(Math.Clamp(_penNormX, 0.0, 1.0) * Math.Max(1, head.Width - 1));
            int py = head.OffsetY + (int)(Math.Clamp(_penNormY, 0.0, 1.0) * Math.Max(1, head.Height - 1));

            uint pFlags = NativeMethods.POINTER_FLAG_NONE;
            if (_penInRange) pFlags |= NativeMethods.POINTER_FLAG_INRANGE;
            if (_penTipDown) pFlags |= NativeMethods.POINTER_FLAG_INCONTACT | NativeMethods.POINTER_FLAG_FIRSTBUTTON;
            if (_penBarrelDown) pFlags |= NativeMethods.POINTER_FLAG_SECONDBUTTON;

            if (!_prevPenTipDown && _penTipDown)
            {
                pFlags |= NativeMethods.POINTER_FLAG_DOWN;
            }
            else if (_prevPenTipDown && !_penTipDown)
            {
                pFlags |= NativeMethods.POINTER_FLAG_UP;
            }
            else
            {
                pFlags |= NativeMethods.POINTER_FLAG_UPDATE;
            }

            _prevPenTipDown = _penTipDown;
            _prevPenInRange = _penInRange;

            uint penFlags = NativeMethods.PEN_FLAG_NONE;
            if (_penBarrelDown) penFlags |= NativeMethods.PEN_FLAG_BARREL;
            if (isEraser) penFlags |= NativeMethods.PEN_FLAG_INVERTED | NativeMethods.PEN_FLAG_ERASER;

            var info = new NativeMethods.POINTER_TYPE_INFO
            {
                type = NativeMethods.PT_PEN,
                penInfo = new NativeMethods.POINTER_PEN_INFO
                {
                    pointerInfo = new NativeMethods.POINTER_INFO { pointerType = NativeMethods.PT_PEN, pointerId = 1, pointerFlags = pFlags, ptPixelLocation = new NativeMethods.POINT { X = px, Y = py } },
                    penFlags = penFlags,
                    penMask = NativeMethods.PEN_MASK_PRESSURE | NativeMethods.PEN_MASK_TILT_X | NativeMethods.PEN_MASK_TILT_Y,
                    pressure = _penPressure,
                    tiltX = _penTiltX,
                    tiltY = _penTiltY
                }
            };

            SinglePenBuf[0] = info;
            NativeMethods.InjectSyntheticPointerInput(_penDevice, SinglePenBuf, 1);
        }

        private static void InjectDropFiles(string winPath, int x, int y)
        {
            var screenPt = new NativeMethods.POINT { X = x, Y = y };
            IntPtr hwnd = NativeMethods.WindowFromPoint(screenPt);
            if (hwnd == IntPtr.Zero) return;
            IntPtr rootHwnd = NativeMethods.GetAncestor(hwnd, 2);
            if (rootHwnd != IntPtr.Zero) hwnd = rootHwnd;

            var clientPt = screenPt;
            NativeMethods.ScreenToClient(hwnd, ref clientPt);

            byte[] pathBytes = Encoding.Unicode.GetBytes(winPath + "\0\0");
            int headerSize = Marshal.SizeOf<NativeMethods.DROPFILES>();
            IntPtr hGlobal = NativeMethods.GlobalAlloc(0x0042, (UIntPtr)(headerSize + pathBytes.Length));
            if (hGlobal == IntPtr.Zero) return;

            IntPtr ptr = NativeMethods.GlobalLock(hGlobal);
            try
            {
                var df = new NativeMethods.DROPFILES { pFiles = (uint)headerSize, pt = clientPt, fNC = false, fWide = true };
                Marshal.StructureToPtr(df, ptr, false);
                Marshal.Copy(pathBytes, 0, IntPtr.Add(ptr, headerSize), pathBytes.Length);
            }
            finally { NativeMethods.GlobalUnlock(hGlobal); }

            if (!NativeMethods.PostMessageW(hwnd, NativeMethods.WM_DROPFILES, hGlobal, IntPtr.Zero))
            {
                NativeMethods.GlobalFree(hGlobal);
            }
        }

        private static void StartWin32MessageLoopThread()
        {
            _staThread = new Thread(() =>
            {
                using var msgWin = new ClipboardMessageWindow();

                _uiSyncContext = SynchronizationContext.Current ?? new WindowsFormsSynchronizationContext();
                SynchronizationContext.SetSynchronizationContext(_uiSyncContext);

                _winEventProc = (hHook, evt, winHwnd, idObj, idChild, threadId, eventTime) =>
                {
                    if (evt == 0x0003)
                    {
                        if (winHwnd == IntPtr.Zero) return;
                        NativeMethods.GetWindowThreadProcessId(winHwnd, out uint winPid);
                        if (winPid == 0) return;
                        try
                        {
                            using var proc = Process.GetProcessById((int)winPid);
                            SetProcessMemoryPriority(proc, NativeMethods.MEMORY_PRIORITY_NORMAL);
                        }
                        catch { }

                        CancellationToken token;
                        lock (DemoteLock)
                        {
                            _demoteCts?.Cancel();
                            _demoteCts?.Dispose();
                            _demoteCts = new CancellationTokenSource();
                            token = _demoteCts.Token;
                        }
                        Task.Delay(3000, token).ContinueWith(t =>
                        {
                            if (t.IsCanceled) return;
                            foreach (string appName in ManagedAdobeApps)
                            {
                                foreach (var proc in Process.GetProcessesByName(appName))
                                {
                                    using (proc)
                                    {
                                        if (proc.Id == winPid) continue;
                                        try
                                        {
                                            SetProcessMemoryPriority(proc, NativeMethods.MEMORY_PRIORITY_VERY_LOW);
                                        }
                                        catch { }
                                    }
                                }
                            }
                        }, TaskScheduler.Default);
                        return;
                    }
                    if (idObj != 0 || idChild != 0 || winHwnd == IntPtr.Zero || !NativeMethods.IsWindowVisible(winHwnd))
                        return;

                    uint style = (uint)NativeMethods.GetWindowLongW(winHwnd, NativeMethods.GWL_STYLE);
                    uint exStyle = (uint)NativeMethods.GetWindowLongW(winHwnd, NativeMethods.GWL_EXSTYLE);
                    if ((style & 0x00C00000) == 0 && (style & 0x00400000) == 0)
                        return;

                    NativeMethods.GetWindowThreadProcessId(winHwnd, out uint winPid2);
                    HeadSession? targetHead = null;
                    foreach (var head in ActiveHeads.Values)
                    {
                        if (winHwnd == head.Hwnd) return;
                        if (head.AppProcess != null && head.AppProcess.Id == winPid2)
                        {
                            if ((head.Hwnd == IntPtr.Zero || !NativeMethods.IsWindow(head.Hwnd)) &&
                                (exStyle & NativeMethods.WS_EX_TOOLWINDOW) == 0 &&
                                NativeMethods.GetWindowRect(winHwnd, out var mainRect) &&
                                (mainRect.Right - mainRect.Left) >= 600 && (mainRect.Bottom - mainRect.Top) >= 400)
                            {
                                head.Hwnd = winHwnd;
                                RecalculateVirtualLayout();
                                return;
                            }
                            targetHead = head;
                            break;
                        }
                    }

                    if (targetHead == null)
                    {
                        IntPtr fgHwnd = NativeMethods.GetForegroundWindow();
                        if (fgHwnd != IntPtr.Zero)
                        {
                            NativeMethods.GetWindowThreadProcessId(fgHwnd, out uint fgPid);
                            targetHead = ActiveHeads.Values.FirstOrDefault(h => h.AppProcess != null && h.AppProcess.Id == fgPid);
                        }
                    }

                    if (targetHead != null && NativeMethods.GetWindowRect(winHwnd, out var rect))
                    {
                        int dlgW = rect.Right - rect.Left;
                        int dlgH = rect.Bottom - rect.Top;
                        if (rect.Left < targetHead.OffsetX || rect.Right > (targetHead.OffsetX + targetHead.Width))
                        {
                            int targetX = targetHead.OffsetX + Math.Max(0, (targetHead.Width - dlgW) / 2);
                            int targetY = Math.Max(0, (targetHead.Height - dlgH) / 2);
                            NativeMethods.SetWindowPos(winHwnd, IntPtr.Zero, targetX, targetY, 0, 0, 0x0001 | 0x0004 | 0x0010);
                        }
                    }
                };

                NativeMethods.SetWinEventHook(0x0003, 0x0003, IntPtr.Zero, _winEventProc, 0, 0, 0x0002);
                NativeMethods.SetWinEventHook(0x8002, 0x8002, IntPtr.Zero, _winEventProc, 0, 0, 0x0002);
                Application.Run();
            });
            _staThread.IsBackground = true;
            _staThread.SetApartmentState(ApartmentState.STA);
            _staThread.Start();
        }

        private static FileSystemWatcher? WatchShortcutDir(string dir, Action onChange)
        {
            if (!Directory.Exists(dir)) return null;
            var fsw = new FileSystemWatcher(dir, "*.lnk") { IncludeSubdirectories = true, EnableRaisingEvents = true };
            fsw.Created += (_, _) => onChange();
            fsw.Changed += (_, _) => onChange();
            fsw.Deleted += (_, _) => onChange();
            fsw.Renamed += (_, _) => onChange();
            return fsw;
        }

        private static void RunStaCatalogScan()
        {
            var ctx = _uiSyncContext;
            if (ctx != null)
            {
                ctx.Post(_ => ScanAndExportAppCatalog(), null);
            }
            else
            {
                var t = new Thread(ScanAndExportAppCatalog) { IsBackground = true };
                t.SetApartmentState(ApartmentState.STA);
                t.Start();
            }
        }

        private static async Task RunAppDiscoveryWatcherAsync(CancellationToken ct)
        {
            for (int i = 0; i < 50 && !Directory.Exists(@"U:\"); i++)
            {
                await Task.Delay(200, ct);
            }

            string commonProg = Environment.GetFolderPath(Environment.SpecialFolder.CommonPrograms);
            string userProg = Environment.GetFolderPath(Environment.SpecialFolder.Programs);

            Action triggerDebouncedScan = () =>
            {
                CancellationToken token;
                lock (ScanLock)
                {
                    _scanCts?.Cancel();
                    _scanCts?.Dispose();
                    _scanCts = new CancellationTokenSource();
                    token = _scanCts.Token;
                }
                Task.Delay(3000, token).ContinueWith(t =>
                {
                    if (!t.IsCanceled) RunStaCatalogScan();
                }, TaskScheduler.Default);
            };

            using var fsw1 = WatchShortcutDir(commonProg, triggerDebouncedScan);
            using var fsw2 = WatchShortcutDir(userProg, triggerDebouncedScan);

            RunStaCatalogScan();
            try { await Task.Delay(Timeout.Infinite, ct); } catch { }
        }

        private static void ScanAndExportAppCatalog()
        {
            try
            {
                string iconsDir = @"U:\SymbiontIcons";
                Directory.CreateDirectory(iconsDir);

                string progData = Environment.GetFolderPath(Environment.SpecialFolder.CommonPrograms);
                string appData = Environment.GetFolderPath(Environment.SpecialFolder.Programs);

                var lnkFiles = new List<string>();
                if (Directory.Exists(progData)) lnkFiles.AddRange(Directory.GetFiles(progData, "*.lnk", SearchOption.AllDirectories));
                if (Directory.Exists(appData)) lnkFiles.AddRange(Directory.GetFiles(appData, "*.lnk", SearchOption.AllDirectories));

                var filterKeywords = new[] { "uninstall", "unins", "remove", "repair", "readme", "help", "cmd.exe", "powershell.exe", "msiexec.exe" };
                var appList = new List<AppEntry>();
                var seenSlugs = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                var usedDisplayIds = new HashSet<int> { 0, 1, 2, 3 };
                var pathBuf = new StringBuilder(1024);

                foreach (var lnkPath in lnkFiles)
                {
                    string targetPath = string.Empty;
                    NativeMethods.IShellLinkW? link = null;
                    try
                    {
                        link = (NativeMethods.IShellLinkW)new NativeMethods.ShellLink();
                        ((NativeMethods.IPersistFile)link).Load(lnkPath, 0);
                        pathBuf.Clear();
                        link.GetPath(pathBuf, pathBuf.Capacity, IntPtr.Zero, 0);
                        targetPath = pathBuf.ToString();
                    }
                    catch { }
                    finally
                    {
                        if (link != null) Marshal.ReleaseComObject(link);
                    }
                    if (string.IsNullOrEmpty(targetPath) || !targetPath.EndsWith(".exe", StringComparison.OrdinalIgnoreCase)) continue;

                    string fileName = Path.GetFileName(targetPath).ToLowerInvariant();
                    if (filterKeywords.Any(k => fileName.Contains(k))) continue;

                    string appName = Path.GetFileNameWithoutExtension(lnkPath);
                    string slug = MakeSlug(appName);
                    if (string.IsNullOrEmpty(slug) || !seenSlugs.Add(slug)) continue;

                    try
                    {
                        string pngPath = Path.Combine(iconsDir, $"{slug}.png");
                        if (!File.Exists(pngPath))
                        {
                            using var icon = ExtractHighResIcon(targetPath);
                            if (icon != null)
                            {
                                using var bmp = icon.ToBitmap();
                                bmp.Save(pngPath, ImageFormat.Png);
                            }
                        }
                    }
                    catch { }
                    int displayId = AllocateStableDisplayId(slug, usedDisplayIds);
                    appList.Add(new AppEntry(slug, appName, displayId, targetPath));
                }

                string json = JsonSerializer.Serialize(appList, new JsonSerializerOptions { WriteIndented = true });
                string tmpJson = Path.Combine(iconsDir, "apps.json.tmp");
                string finalJson = Path.Combine(iconsDir, "apps.json");
                File.WriteAllText(tmpJson, json, new System.Text.UTF8Encoding(false));
                File.Move(tmpJson, finalJson, overwrite: true);
                SendControlReply("SYNC_APPS");
            }
            catch { }
        }

        private static Icon? ExtractHighResIcon(string exePath)
        {
            try
            {
                IntPtr[] phicon = new IntPtr[1];
                uint[] piconid = new uint[1];
                uint count = NativeMethods.PrivateExtractIconsW(exePath, 0, 256, 256, phicon, piconid, 1, 0);
                if (count > 0 && phicon[0] != IntPtr.Zero)
                {
                    try
                    {
                        using var nativeIcon = Icon.FromHandle(phicon[0]);
                        return (Icon)nativeIcon.Clone();
                    }
                    finally
                    {
                        NativeMethods.DestroyIcon(phicon[0]);
                    }
                }
            }
            catch { }
            return Icon.ExtractAssociatedIcon(exePath);
        }

        private static string MakeSlug(string text)
        {
            var sb = new StringBuilder();
            foreach (char c in text.ToLowerInvariant())
            {
                if (char.IsLetterOrDigit(c)) sb.Append(c);
                else if (sb.Length > 0 && sb[^1] != '-') sb.Append('-');
            }
            return sb.ToString().TrimEnd('-');
        }

        private static int AllocateStableDisplayId(string slug, HashSet<int> usedIds)
        {
            uint hash = 2166136261u;
            foreach (char c in slug)
            {
                hash ^= c;
                hash *= 16777619u;
            }
            int candidate = 10 + (int)(hash % 54u);
            for (int i = 0; i < 54; i++)
            {
                int id = 10 + ((candidate - 10 + i) % 54);
                if (usedIds.Add(id))
                    return id;
            }
            int overflow = 64;
            while (!usedIds.Add(overflow))
                overflow++;
            return overflow;
        }
    }
}
