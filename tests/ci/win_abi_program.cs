using System;
using System.Collections.Generic;
using System.Linq;
using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using SymbiontGuestCore;

int pktSize = Marshal.SizeOf<InputPacket>();
if (pktSize != 64)
    throw new Exception($"InputPacket méret eltérés: elvárt 64 B, kapott {pktSize} B");

// Valódi Rust -> C# 64B bináris InputPacket ABI ellenőrzés (offset, padding, endianness)
byte[] rustFixture = System.IO.File.ReadAllBytes("_abi_fixture/input_packet_fixture.bin");
if (rustFixture.Length != 64)
    throw new Exception($"Rust InputPacket fixture méret hibás: {rustFixture.Length} B");
InputPacket decoded;
IntPtr ptr = Marshal.AllocHGlobal(64);
try {
    Marshal.Copy(rustFixture, 0, ptr, 64);
    decoded = Marshal.PtrToStructure<InputPacket>(ptr);
    if (decoded.EventType != 16 || decoded.DisplayId != 3 || decoded.Flags != 0x05 ||
        decoded.Code != 0x1234 || decoded.Value != -424242 ||
        decoded.X != 1234.5 || decoded.Y != 678.25 || decoded.Pressure != 0.875 ||
        decoded.TiltX != -15.5 || decoded.TiltY != 22.75 ||
        decoded.TimestampUs != 0x0102030405060708UL)
        throw new Exception($"Rust <-> C# InputPacket bináris ABI eltérés! decoded=({decoded.EventType},{decoded.DisplayId},{decoded.Code},{decoded.Value},{decoded.X},{decoded.Y},{decoded.Pressure},{decoded.TiltX},{decoded.TiltY},0x{decoded.TimestampUs:X})");
    byte[] roundTrip = new byte[64];
    Marshal.StructureToPtr(decoded, ptr, false);
    Marshal.Copy(ptr, roundTrip, 0, 64);
    if (!rustFixture.SequenceEqual(roundTrip))
        throw new Exception("InputPacket C# vissza-szerializáció eltér a Rust bájtsorozattól!");
} finally { Marshal.FreeHGlobal(ptr); }


// Valódi SymbiontGuestCore pure metódusok tesztelése Reflectionnel
var allFlags = System.Reflection.BindingFlags.Static | System.Reflection.BindingFlags.Public | System.Reflection.BindingFlags.NonPublic;
var coreType = typeof(InputPacket).Assembly.GetTypes().First(t => t.GetMethod("MakeSlug", allFlags) != null);
var makeSlug = coreType.GetMethod("MakeSlug", allFlags)!;
var slug = (string)makeSlug.Invoke(null, new object[] { "Adobe Photoshop 2026!" })!;
if (string.IsNullOrWhiteSpace(slug) || slug.Contains(' '))
    throw new Exception($"Hibás MakeSlug kimenet: '{slug}'");
var allocId = coreType.GetMethod("AllocateStableDisplayId", allFlags)!;
var used = new HashSet<int>();
int idA = (int)allocId.Invoke(null, new object[] { slug, used })!;
int idB = (int)allocId.Invoke(null, new object[] { slug, used })!;
if (idA <= 0 || idB <= 0 || idA == idB)
    throw new Exception($"AllocateStableDisplayId ütközés vagy érvénytelen ID: idA={idA}, idB={idB}");
var evdevFn = coreType.GetMethod("TranslateEvdevToWinScanCode", allFlags)!;
foreach (var (evCode, expSc, expExt) in new (ushort, ushort, bool)[] { (30, 0x1E, false), (103, 0x48, true), (105, 0x4B, true), (111, 0x53, true), (0xFFFF, 0, false) }) {
    var er = evdevFn.Invoke(null, new object[] { evCode });
    if (er?.ToString() != $"({expSc}, {expExt})")
        throw new Exception($"TranslateEvdevToWinScanCode({evCode}) eltérés: elvárt ({expSc}, {expExt}), kapott {er}");
}

// IOCTL_VDD_COMMAND (0x0022A000) konstans ellenőrzés
var coreSrc = System.IO.File.ReadAllText("guest/SymbiontGuestCore.cs");
if (!coreSrc.Contains("0x0022A000", StringComparison.OrdinalIgnoreCase))
    throw new Exception("Hiányzó IOCTL_VDD_COMMAND (0x0022A000) a SymbiontGuestCore.cs-ből!");

var ep = new VSockEndPoint(2, 5003);
if ((int)ep.AddressFamily != 40)
    throw new Exception($"AF_VSOCK eltérés: {(int)ep.AddressFamily}");
SocketAddress sa = ep.Serialize();
if (sa.Size != 16)
    throw new Exception($"sockaddr_vm méret eltérés: {sa.Size}");
uint port = BitConverter.ToUInt32(new byte[] { sa[4], sa[5], sa[6], sa[7] }, 0);
uint cid  = BitConverter.ToUInt32(new byte[] { sa[8], sa[9], sa[10], sa[11] }, 0);
if (port != 5003 || cid != 2)
    throw new Exception($"VSockEndPoint szerializáció hibás: cid={cid}, port={port}");

// Valódi SymbiontGuestCore.Program.RecalculateVirtualLayout() teszt Reflectionnel
var progT = typeof(InputPacket).Assembly.GetType("SymbiontGuestCore.Program")!;
var headT = progT.GetNestedType("HeadSession", System.Reflection.BindingFlags.NonPublic | System.Reflection.BindingFlags.Public)!;
var activeHeadsField = progT.GetField("ActiveHeads", System.Reflection.BindingFlags.Static | System.Reflection.BindingFlags.NonPublic)!;
var activeHeads = (System.Collections.IDictionary)activeHeadsField.GetValue(null)!;
var recalcFn = progT.GetMethod("RecalculateVirtualLayout", System.Reflection.BindingFlags.Static | System.Reflection.BindingFlags.NonPublic)!;
activeHeads.Clear();
try {
    object MkHead(uint id, int w, int h) {
        var o = Activator.CreateInstance(headT)!;
        headT.GetProperty("DisplayId")!.SetValue(o, id);
        headT.GetProperty("Width")!.SetValue(o, w);
        headT.GetProperty("Height")!.SetValue(o, h);
        return o;
    }
    var h1 = MkHead(1u, 2560, 1440); var h2 = MkHead(2u, 1920, 1080); var h3 = MkHead(3u, 1280, 800);
    activeHeads[1u] = h1; activeHeads[2u] = h2; activeHeads[3u] = h3;
    recalcFn.Invoke(null, null);
    int ox1 = (int)headT.GetProperty("OffsetX")!.GetValue(h1)!;
    int ox2 = (int)headT.GetProperty("OffsetX")!.GetValue(h2)!;
    int ox3 = (int)headT.GetProperty("OffsetX")!.GetValue(h3)!;
    if (ox1 != 0 || ox2 != 2560 || ox3 != 4480)
        throw new Exception($"Valódi RecalculateVirtualLayout() hibás: {ox1}/{ox2}/{ox3}");
    var sbf = System.Reflection.BindingFlags.Static | System.Reflection.BindingFlags.NonPublic;
    var penDevF = progT.GetField("_penDevice", sbf)!;
    var injectPen = progT.GetMethod("InjectPenFrame", sbf)!;
    var penBuf = (Array)progT.GetField("SinglePenBuf", sbf)!.GetValue(null)!;
    penDevF.SetValue(null, new IntPtr(1));
    try {
        progT.GetField("_penPressure", sbf)!.SetValue(null, 0u);
        progT.GetField("_penTiltX", sbf)!.SetValue(null, 0);
        progT.GetField("_penTiltY", sbf)!.SetValue(null, 0);
        penBuf.SetValue(Activator.CreateInstance(penBuf.GetType().GetElementType()!), 0);
        var dispPktFn = progT.GetMethod("DispatchInputPacket", sbf)!;
        dispPktFn.Invoke(null, new object?[] { decoded, null });
        uint dp = (uint)progT.GetField("_penPressure", sbf)!.GetValue(null)!;
        int dtx = (int)progT.GetField("_penTiltX", sbf)!.GetValue(null)!;
        int dty = (int)progT.GetField("_penTiltY", sbf)!.GetValue(null)!;
        if (dp < 895u || dp > 897u || dtx < -16 || dtx > -15 || dty < 22 || dty > 23)
            throw new Exception($"DispatchInputPacket Rust->C# pen state hibás: p={dp}, tx={dtx}, ty={dty}");
        var dpti = penBuf.GetValue(0)!;
        if ((uint)dpti.GetType().GetField("type")!.GetValue(dpti)! != 3u)
            throw new Exception("DispatchInputPacket nem töltötte a SinglePenBuf[0] PT_PEN keretet!");
        progT.GetField("_penInRange", sbf)!.SetValue(null, true);
        progT.GetField("_penTipDown", sbf)!.SetValue(null, true);
        progT.GetField("_penBarrelDown", sbf)!.SetValue(null, true);
        progT.GetField("_penPressure", sbf)!.SetValue(null, 896u);
        progT.GetField("_penTiltX", sbf)!.SetValue(null, -15);
        progT.GetField("_penTiltY", sbf)!.SetValue(null, 22);
        progT.GetField("_penNormX", sbf)!.SetValue(null, 0.5);
        progT.GetField("_penNormY", sbf)!.SetValue(null, 1.0);
        injectPen.Invoke(null, new object[] { h2, true });
        var pti = penBuf.GetValue(0)!;
        var ptiT = pti.GetType();
        if ((uint)ptiT.GetField("type")!.GetValue(pti)! != 3u) throw new Exception("InjectPenFrame type != PT_PEN");
        var pi = ptiT.GetField("penInfo")!.GetValue(pti)!;
        var piT = pi.GetType();
        if ((uint)piT.GetField("pressure")!.GetValue(pi)! != 896u || (int)piT.GetField("tiltX")!.GetValue(pi)! != -15 || (int)piT.GetField("tiltY")!.GetValue(pi)! != 22 || (uint)piT.GetField("penFlags")!.GetValue(pi)! == 0u)
            throw new Exception("InjectPenFrame penInfo mezők hibásak!");
        var pinfo = piT.GetField("pointerInfo")!.GetValue(pi)!;
        var pt = pinfo.GetType().GetField("ptPixelLocation")!.GetValue(pinfo)!;
        int rpx = (int)pt.GetType().GetField("X")!.GetValue(pt)!;
        int rpy = (int)pt.GetType().GetField("Y")!.GetValue(pt)!;
        if (rpx < 3519 || rpx > 3521 || rpy < 1079 || rpy > 1080)
            throw new Exception($"Valódi InjectPenFrame PT_PEN koordináta hibás: ({rpx}, {rpy})");
    } finally { penDevF.SetValue(null, IntPtr.Zero); }
    var evtEnumT = typeof(InputPacket).Assembly.GetTypes().First(t => t.IsEnum && t.Name == "InputEventType");
    var dispPkt2 = progT.GetMethod("DispatchInputPacket", sbf)!;
    var resizePkt = new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "DisplayResize")), DisplayId = 2, Code = 1603, Value = 901, X = 1603.0, Y = 901.0 };
    dispPkt2.Invoke(null, new object?[] { resizePkt, null });
    int rw2 = (int)headT.GetProperty("Width")!.GetValue(h2)!;
    int rh2 = (int)headT.GetProperty("Height")!.GetValue(h2)!;
    if ((rw2 & 3) != 0 || (rh2 & 3) != 0 || rw2 != 1600 || rh2 != 900) throw new Exception($"DispatchInputPacket DisplayResize 4B align hibás: {rw2}x{rh2}");
    var closePkt = new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "DisplayClose")), DisplayId = 2, Code = 2 };
    dispPkt2.Invoke(null, new object?[] { closePkt, null });
    var lcr = (DateTime)(headT.GetProperty("LastCloseRequestUtc")?.GetValue(h2) ?? headT.GetField("LastCloseRequestUtc")!.GetValue(h2)!);
    if (lcr == default) throw new Exception("DispatchInputPacket DisplayClose nem hívta a RequestCloseHead(2)-t!");
    var dummyProc = System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo("ping.exe", "-n 30 127.0.0.1") { UseShellExecute = false, CreateNoWindow = true })!;
    try {
        var apProp = headT.GetProperty("AppProcess");
        if (apProp != null) apProp.SetValue(h2, dummyProc);
        else headT.GetField("AppProcess")!.SetValue(h2, dummyProc);
        dispPkt2.Invoke(null, new object?[] { closePkt, null });
        if (!dummyProc.WaitForExit(3000)) throw new Exception("2. DisplayClose (<5s) nem lőtte le (Kill) az AppProcess-t!");
        if (apProp != null) apProp.SetValue(h2, null);
        else headT.GetField("AppProcess")!.SetValue(h2, null);
    } finally { try { if (!dummyProc.HasExited) dummyProc.Kill(); } catch { } dummyProc.Dispose(); }
    var h0 = MkHead(0u, 1920, 1080); activeHeads[0u] = h0;
    dispPkt2.Invoke(null, new object?[] { new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "DisplayClose")), DisplayId = 0, Code = 0 }, null });
    if (activeHeads.Contains(0u)) throw new Exception("DisplayClose(0) nem távolította el a 0-ás headet!");
    var batchBuf = (Array)progT.GetField("BatchInputBuf", sbf)!.GetValue(null)!;
    var batchCntF = progT.GetField("_batchInputCount", sbf)!;
    batchCntF.SetValue(null, 0);
    foreach (var evPkt in new[] {
        new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "MouseMoveAbs")), DisplayId = 1, X = 0.5, Y = 0.5 },
        new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "MouseMoveRel")), DisplayId = 1, X = 10.0, Y = -5.0 },
        new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "MouseButton")), DisplayId = 1, Code = 0x110, Value = 1 },
        new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "MouseButton")), DisplayId = 1, Code = 0x110, Value = 0 },
        new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "MouseScroll")), DisplayId = 1, X = 120.0, Y = -120.0 },
        new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "KeyboardKey")), DisplayId = 1, Code = 30, Value = 1 },
        new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "KeyboardKey")), DisplayId = 1, Code = 30, Value = 0 },
    }) dispPkt2.Invoke(null, new object?[] { evPkt, null });
    int bCnt = (int)batchCntF.GetValue(null)!;
    if (bCnt != 8) throw new Exception($"BatchInputBuf elemszám eltérés: elvárt 8, kapott {bCnt}");
    object GetU(int idx, string member) { var it = batchBuf.GetValue(idx)!; var u = it.GetType().GetField("U")!.GetValue(it)!; return u.GetType().GetField(member)!.GetValue(u)!; }
    uint GetInpType(int idx) { var it = batchBuf.GetValue(idx)!; return Convert.ToUInt32(it.GetType().GetField("type")!.GetValue(it)!); }
    var mi0 = GetU(0, "mi"); var mi1 = GetU(1, "mi"); var mi2 = GetU(2, "mi"); var mi3 = GetU(3, "mi"); var mi4 = GetU(4, "mi"); var mi5 = GetU(5, "mi");
    var ki6 = GetU(6, "ki"); var ki7 = GetU(7, "ki");
    if (GetInpType(0) != 0u || Convert.ToUInt32(mi0.GetType().GetField("dwFlags")!.GetValue(mi0)!) != (0x0001u | 0x4000u | 0x8000u)) throw new Exception("BatchInputBuf[0] MouseMoveAbs hibás!");
    if (Convert.ToInt32(mi1.GetType().GetField("dx")!.GetValue(mi1)!) != 10 || Convert.ToInt32(mi1.GetType().GetField("dy")!.GetValue(mi1)!) != -5) throw new Exception("BatchInputBuf[1] MouseMoveRel hibás!");
    if (Convert.ToUInt32(mi2.GetType().GetField("dwFlags")!.GetValue(mi2)!) != 0x0002u || Convert.ToUInt32(mi3.GetType().GetField("dwFlags")!.GetValue(mi3)!) != 0x0004u) throw new Exception("BatchInputBuf[2..3] MouseButton hibás!");
    if (Convert.ToUInt32(mi4.GetType().GetField("dwFlags")!.GetValue(mi4)!) != 0x0800u || Convert.ToUInt32(mi4.GetType().GetField("mouseData")!.GetValue(mi4)!) != 120u) throw new Exception("BatchInputBuf[4] MouseScroll Y hibás!");
    if (Convert.ToUInt32(mi5.GetType().GetField("dwFlags")!.GetValue(mi5)!) != 0x01000u || Convert.ToUInt32(mi5.GetType().GetField("mouseData")!.GetValue(mi5)!) != 120u) throw new Exception("BatchInputBuf[5] MouseScroll X hibás!");
    if (GetInpType(6) != 1u || Convert.ToUInt16(ki6.GetType().GetField("wScan")!.GetValue(ki6)!) != 0x1E || Convert.ToUInt32(ki6.GetType().GetField("dwFlags")!.GetValue(ki6)!) != 0x0008u) throw new Exception("BatchInputBuf[6] KeyboardKey down hibás!");
    if (GetInpType(7) != 1u || Convert.ToUInt16(ki7.GetType().GetField("wScan")!.GetValue(ki7)!) != 0x1E || Convert.ToUInt32(ki7.GetType().GetField("dwFlags")!.GetValue(ki7)!) != 0x000Au) throw new Exception("BatchInputBuf[7] KeyboardKey up hibás!");
    batchCntF.SetValue(null, 0);
    dispPkt2.Invoke(null, new object?[] { new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "MouseButton")), DisplayId = 1, Code = 0x999, Value = 1 }, null });
    if ((int)batchCntF.GetValue(null)! != 0) throw new Exception("Ismeretlen MouseButton (0x999) nem kerülhet a BatchInputBuf-ba!");
    dispPkt2.Invoke(null, new object?[] { new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "KeyboardKey")), DisplayId = 1, Code = 0xFFFF, Value = 1 }, null });
    if ((int)batchCntF.GetValue(null)! != 0) throw new Exception("Ismeretlen KeyboardKey (0xFFFF) nem kerülhet a BatchInputBuf-ba!");
    var clipBytes = System.Text.Encoding.UTF8.GetBytes("SymbiontClipOK");
    dispPkt2.Invoke(null, new object?[] { new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "ClipboardSync")), DisplayId = 1, Value = clipBytes.Length }, clipBytes });
    if ((string?)progT.GetField("_lastClipboardText", sbf)!.GetValue(null) != "SymbiontClipOK") throw new Exception("DispatchInputPacket ClipboardSync nem frissítette a _lastClipboardText mezőt!");
    var dndBytes = System.Text.Encoding.UTF8.GetBytes(@"Z:\project\scene.psd");
    dispPkt2.Invoke(null, new object?[] { new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "DragDropPath")), DisplayId = 1, Value = dndBytes.Length, X = 0.5, Y = 0.5 }, dndBytes });
    dispPkt2.Invoke(null, new object?[] { new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "TabletFrame")), DisplayId = 1, Flags = 0x05, X = 0.5, Y = 0.5, Pressure = 2.5, TiltX = -150.0, TiltY = 150.0 }, null });
    if ((uint)progT.GetField("_penPressure", sbf)!.GetValue(null)! != 1024u || (int)progT.GetField("_penTiltX", sbf)!.GetValue(null)! != -90 || (int)progT.GetField("_penTiltY", sbf)!.GetValue(null)! != 90)
        throw new Exception("TabletFrame határérték-clamping hibás (elvárt: 1024, -90, 90)!");
    penDevF.SetValue(null, new IntPtr(1));
    try {
        progT.GetField("_prevPenTipDown", sbf)!.SetValue(null, false);
        progT.GetField("_prevPenInRange", sbf)!.SetValue(null, false);
        progT.GetField("_penInRange", sbf)!.SetValue(null, true);
        progT.GetField("_penTipDown", sbf)!.SetValue(null, true);
        uint GetPF() { var x = penBuf.GetValue(0)!; var pi0 = x.GetType().GetField("penInfo")!.GetValue(x)!; var po0 = pi0.GetType().GetField("pointerInfo")!.GetValue(pi0)!; return (uint)po0.GetType().GetField("pointerFlags")!.GetValue(po0)!; }
        injectPen.Invoke(null, new object[] { h2, false });
        if ((GetPF() & 0x00010000u) == 0u) throw new Exception("InjectPenFrame hiányzó POINTER_FLAG_DOWN!");
        injectPen.Invoke(null, new object[] { h2, false });
        if ((GetPF() & 0x00020000u) == 0u) throw new Exception("InjectPenFrame hiányzó POINTER_FLAG_UPDATE!");
        progT.GetField("_penTipDown", sbf)!.SetValue(null, false);
        injectPen.Invoke(null, new object[] { h2, false });
        if ((GetPF() & 0x00040000u) == 0u) throw new Exception("InjectPenFrame hiányzó POINTER_FLAG_UP!");
        progT.GetField("_penInRange", sbf)!.SetValue(null, false);
        injectPen.Invoke(null, new object[] { h2, false });
        penBuf.SetValue(Activator.CreateInstance(penBuf.GetType().GetElementType()!), 0);
        injectPen.Invoke(null, new object[] { h2, false });
        var oo = penBuf.GetValue(0)!;
        if ((uint)oo.GetType().GetField("type")!.GetValue(oo)! != 0u) throw new Exception("InjectPenFrame out-of-range nem tért vissza korán!");
    } finally { penDevF.SetValue(null, IntPtr.Zero); }
    dispPkt2.Invoke(null, new object?[] { new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "MouseMoveAbs")), DisplayId = 99, X = 0.25, Y = 0.75 }, null });
    batchCntF.SetValue(null, 0);
    foreach (var extraPkt in new[] {
        new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "MouseButton")), DisplayId = 1, Code = 0x111, Value = 1 },
        new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "MouseButton")), DisplayId = 1, Code = 0x111, Value = 0 },
        new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "MouseButton")), DisplayId = 1, Code = 0x112, Value = 1 },
        new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "MouseButton")), DisplayId = 1, Code = 0x112, Value = 0 },
        new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "MouseButton")), DisplayId = 1, Code = 0x113, Value = 1 },
        new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "MouseButton")), DisplayId = 1, Code = 0x113, Value = 0 },
        new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "MouseButton")), DisplayId = 1, Code = 0x114, Value = 1 },
        new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "MouseButton")), DisplayId = 1, Code = 0x114, Value = 0 },
        new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT, "MouseButton")), DisplayId = 1, Code = 0x999, Value = 1 },
    }) dispPkt2.Invoke(null, new object?[] { extraPkt, null });
    if ((int)batchCntF.GetValue(null)! != 8) throw new Exception($"Extra MouseButton elemszám eltérés: elvárt 8, kapott {batchCntF.GetValue(null)}");
    var expBtns = new (uint fl, uint md)[] { (0x0008u, 0u), (0x0010u, 0u), (0x0020u, 0u), (0x0040u, 0u), (0x0080u, 1u), (0x0100u, 1u), (0x0080u, 2u), (0x0100u, 2u) };
    for (int bi = 0; bi < expBtns.Length; bi++) {
        var bmi = GetU(bi, "mi");
        uint bfl = Convert.ToUInt32(bmi.GetType().GetField("dwFlags")!.GetValue(bmi)!);
        uint bmd = Convert.ToUInt32(bmi.GetType().GetField("mouseData")!.GetValue(bmi)!);
        if (bfl != expBtns[bi].fl || bmd != expBtns[bi].md)
            throw new Exception($"Extra MouseButton[{bi}] hibás: flags=0x{bfl:X}, data={bmd} (elvárt 0x{expBtns[bi].fl:X}/{expBtns[bi].md})");
    }
    batchCntF.SetValue(null, 0);
    progT.GetMethod("InjectDropFiles", sbf)!.Invoke(null, new object[] { @"Z:\test.psd", -99999, -99999 });
    var staleH2 = MkHead(2u, 800, 600);
    progT.GetMethod("DetachDynamicHead", sbf)!.Invoke(null, new object?[] { 2u, staleH2 });
    if (!activeHeads.Contains(2u)) throw new Exception("DetachDynamicHead eltérő expectedSession mellett is eltávolította a 2-es headet!");
    progT.GetMethod("DetachDynamicHead", sbf)!.Invoke(null, new object?[] { 2u, h2 });
    if (activeHeads.Contains(2u)) throw new Exception("DetachDynamicHead(2) nem távolította el a 2-es headet!");
    if ((int)headT.GetProperty("OffsetX")!.GetValue(h1)! != 0 || (int)headT.GetProperty("OffsetX")!.GetValue(h3)! != 2560) throw new Exception("DetachDynamicHead(2) nem reflow-olta a head3 OffsetX-et!");
} finally { activeHeads.Clear(); }

var asmTypes = typeof(InputPacket).Assembly.GetTypes();
if (asmTypes.Length < 3)
    throw new Exception($"Túl kevés típus a SymbiontGuestCore.dll-ben: {asmTypes.Length}");
foreach (var t in asmTypes)
foreach (var m in t.GetMethods(System.Reflection.BindingFlags.Static | System.Reflection.BindingFlags.Public | System.Reflection.BindingFlags.NonPublic)) {
    var attr = (DllImportAttribute?)Attribute.GetCustomAttribute(m, typeof(DllImportAttribute));
    if (attr == null) continue;
    if (!NativeLibrary.TryLoad(attr.Value, out var h)) throw new Exception($"Hiányzó Win32 DLL: {attr.Value}");
    string epName = attr.EntryPoint ?? m.Name;
    if (!NativeLibrary.TryGetExport(h, epName, out _) && !NativeLibrary.TryGetExport(h, epName + "W", out _) && !NativeLibrary.TryGetExport(h, epName + "A", out _))
        throw new Exception($"Hiányzó P/Invoke export: {attr.Value}!{epName}");
}
var progType = typeof(InputPacket).Assembly.GetType("SymbiontGuestCore.Program") ?? throw new Exception("Program hiányzik");
var bf = System.Reflection.BindingFlags.Static | System.Reflection.BindingFlags.NonPublic | System.Reflection.BindingFlags.Public;
int curScale = (int)(progType.GetMethod("GetCurrentScalePercent", bf)?.Invoke(null, null) ?? throw new Exception("GetCurrentScalePercent hiányzik"));
if (curScale < 100 || curScale > 500) throw new Exception($"Hibás DPI skála: {curScale}");
bool focusZero = (bool)(progType.GetMethod("GiveFocusSafe", bf)?.Invoke(null, new object[] { IntPtr.Zero }) ?? throw new Exception("GiveFocusSafe hiányzik"));
if (focusZero) throw new Exception("GiveFocusSafe(0) nem lehet true");
bool badDpi = (bool)(progType.GetMethod("SetLiveDpiScale", bf)?.Invoke(null, new object[] { 111 }) ?? throw new Exception("SetLiveDpiScale hiányzik"));
if (badDpi) throw new Exception("SetLiveDpiScale(111) nem lehet true!");
bool noVdd = (bool)(progType.GetMethod("SendVddCommand", bf)?.Invoke(null, new object[] { "PING" }) ?? throw new Exception("SendVddCommand hiányzik"));
if (noVdd) throw new Exception("SendVddCommand('PING') VDD nélkül nem lehet true!");
(progType.GetMethod("FindPrimaryGuesthouseDisplay", bf) ?? throw new Exception("FindPrimaryGuesthouseDisplay hiányzik")).Invoke(null, null);
string gSrc = System.IO.File.ReadAllText("guest/SymbiontGuestCore.cs");
foreach (var k in new[]{"SET_SCALE","FOCUS_HEAD","HOLLOW_TILE","PREPARE_S4","SLEEP_S3","HIBERNATE_NOW","WAKE_ACTIVE"}) if (!gSrc.Contains($"case \"{k}\":")) throw new Exception($"Hiányzó parancs: {k}");
if (!gSrc.Contains("case \"SPAWN_HEAD\":") || !gSrc.Contains("InputEventType.DisplayClose")) throw new Exception("Hiányzó SPAWN_HEAD vagy InputEventType.DisplayClose!");

// Valódi élő 5001 / 5002 / 5003 szerver/telemetria drót-teszt loopback TCP teszt-transporton (env-gated)
static int GetFreeTcpPort() {
    using var l = new TcpListener(IPAddress.Loopback, 0);
    l.Start();
    return ((IPEndPoint)l.LocalEndpoint).Port;
}

// 2A. Élő 5001 (RunInputForwardingServerAsync): chunkolt 64B Rust TabletFrame + összeolvasztott ClipboardSync + 4B DisplayResize
{
    var sbf2 = System.Reflection.BindingFlags.Static | System.Reflection.BindingFlags.NonPublic;
    int p5001 = GetFreeTcpPort();
    Environment.SetEnvironmentVariable("SYMBIONT_TEST_INPUT_TCP_PORT", p5001.ToString());
    var activeHeads2 = (System.Collections.IDictionary)progT.GetField("ActiveHeads", sbf2)!.GetValue(null)!;
    var headT2 = progT.GetNestedType("HeadSession", sbf2 | System.Reflection.BindingFlags.Public)!;
    var penDevF2 = progT.GetField("_penDevice", sbf2)!;
    var runInputFn = progT.GetMethod("RunInputForwardingServerAsync", sbf2)!;
    var evtEnumT2 = typeof(InputPacket).Assembly.GetTypes().First(t => t.IsEnum && t.Name == "InputEventType");
    object MkH(uint id, int w, int h) {
        var o = Activator.CreateInstance(headT2)!;
        headT2.GetProperty("DisplayId")!.SetValue(o, id);
        headT2.GetProperty("Width")!.SetValue(o, w);
        headT2.GetProperty("Height")!.SetValue(o, h);
        return o;
    }
    static byte[] ToBytes(InputPacket p) {
        byte[] b = new byte[64];
        IntPtr m = Marshal.AllocHGlobal(64);
        try { Marshal.StructureToPtr(p, m, false); Marshal.Copy(m, b, 0, 64); }
        finally { Marshal.FreeHGlobal(m); }
        return b;
    }
    activeHeads2.Clear();
    var wh1 = MkH(1u, 1920, 1080); var wh2 = MkH(2u, 1920, 1080); var wh3 = MkH(3u, 1280, 800);
    activeHeads2[1u] = wh1; activeHeads2[2u] = wh2; activeHeads2[3u] = wh3;
    penDevF2.SetValue(null, new IntPtr(1));
    progT.GetField("_penPressure", sbf2)!.SetValue(null, 0u);
    progT.GetField("_lastClipboardText", sbf2)!.SetValue(null, "");
    using var cts5001 = new System.Threading.CancellationTokenSource();
    var srv5001Task = (System.Threading.Tasks.Task)runInputFn.Invoke(null, new object[] { cts5001.Token })!;
    try {
        using var cli = new TcpClient();
        bool connOk = false;
        for (int tries = 0; tries < 40; tries++) {
            try { cli.Connect(IPAddress.Loopback, p5001); connOk = true; break; }
            catch { System.Threading.Thread.Sleep(50); }
        }
        if (!connOk) throw new Exception("5001 loopback tesztszerver nem indult el!");
        using var ns = cli.GetStream();
        // 1) Chunkolt 64B Rust TabletFrame (17B + 47B)
        ns.Write(rustFixture, 0, 17); ns.Flush();
        System.Threading.Thread.Sleep(25);
        ns.Write(rustFixture, 17, 47); ns.Flush();
        // 2) Összeolvasztott ClipboardSync + UTF-8 payload + DisplayResize(1603x901 -> 1600x900)
        byte[] clipPay = System.Text.Encoding.UTF8.GetBytes("SymbiontWireClip5001");
        byte[] clipHdr = ToBytes(new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT2, "ClipboardSync")), DisplayId = 1, Value = clipPay.Length });
        byte[] rszHdr = ToBytes(new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT2, "DisplayResize")), DisplayId = 2, Code = 2, X = 1603.0, Y = 901.0 });
        byte[] combo = new byte[clipHdr.Length + clipPay.Length + rszHdr.Length];
        Buffer.BlockCopy(clipHdr, 0, combo, 0, clipHdr.Length);
        Buffer.BlockCopy(clipPay, 0, combo, clipHdr.Length, clipPay.Length);
        Buffer.BlockCopy(rszHdr, 0, combo, clipHdr.Length + clipPay.Length, rszHdr.Length);
        ns.Write(combo, 0, 40); ns.Flush();
        System.Threading.Thread.Sleep(20);
        ns.Write(combo, 40, combo.Length - 40); ns.Flush();

        bool wireOk = false;
        for (int w = 0; w < 60; w++) {
            uint wp = (uint)progT.GetField("_penPressure", sbf2)!.GetValue(null)!;
            string? wclip = (string?)progT.GetField("_lastClipboardText", sbf2)!.GetValue(null);
            int ww2 = (int)headT2.GetProperty("Width")!.GetValue(wh2)!;
            int wh2v = (int)headT2.GetProperty("Height")!.GetValue(wh2)!;
            if (wp >= 895u && wp <= 897u && wclip == "SymbiontWireClip5001" && ww2 == 1600 && wh2v == 900) {
                wireOk = true; break;
            }
            System.Threading.Thread.Sleep(50);
        }
        if (!wireOk) throw new Exception("Élő 5001 stream-keretezés (chunkolt TabletFrame + ClipboardSync + DisplayResize) sikertelen!");
        // 3) Túlméretezett ClipboardSync (Value=99999999) DoS/OOM védelem + 2. kliens újracsatlakozás
        byte[] dosHdr = ToBytes(new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT2, "ClipboardSync")), DisplayId = 1, Value = 99_999_999 });
        ns.Write(dosHdr, 0, dosHdr.Length); ns.Flush();
        ns.Close(); cli.Close();
        System.Threading.Thread.Sleep(150);
        using var cli2 = new TcpClient();
        bool conn2Ok = false;
        for (int tries = 0; tries < 40; tries++) {
            try { cli2.Connect(IPAddress.Loopback, p5001); conn2Ok = true; break; }
            catch { System.Threading.Thread.Sleep(50); }
        }
        if (!conn2Ok) throw new Exception("5001 szerver nem fogadott új kapcsolatot túlméretezett payload után!");
        using var ns2 = cli2.GetStream();
        byte[] rsz2 = ToBytes(new InputPacket { EventType = Convert.ToByte(Enum.Parse(evtEnumT2, "DisplayResize")), DisplayId = 2, Code = 2, X = 1283.0, Y = 721.0 });
        ns2.Write(rsz2, 0, rsz2.Length); ns2.Flush();
        bool recOk = false;
        for (int w = 0; w < 60; w++) {
            if ((int)headT2.GetProperty("Width")!.GetValue(wh2)! == 1280 && (int)headT2.GetProperty("Height")!.GetValue(wh2)! == 720) { recOk = true; break; }
            System.Threading.Thread.Sleep(50);
        }
        if (!recOk) throw new Exception($"5001 szerver nem dolgozta fel a 2. kapcsolat DisplayResize csomagját DoS-próba után! (w={headT2.GetProperty("Width")!.GetValue(wh2)}, h={headT2.GetProperty("Height")!.GetValue(wh2)}, srv={srv5001Task.Status})");
    } finally {
        cts5001.Cancel();
        System.Threading.Tasks.Task.WhenAny(srv5001Task, System.Threading.Tasks.Task.Delay(1000)).Wait();
        penDevF2.SetValue(null, IntPtr.Zero);
        activeHeads2.Clear();
        Environment.SetEnvironmentVariable("SYMBIONT_TEST_INPUT_TCP_PORT", null);
    }
}

// 2B. Élő 5002 (RunHostControlServerAsync + RunControlReplyWriterAsync): kétirányú parancs + válasz drót-teszt
{
    var sbf2 = System.Reflection.BindingFlags.Static | System.Reflection.BindingFlags.NonPublic;
    int p5002 = GetFreeTcpPort();
    Environment.SetEnvironmentVariable("SYMBIONT_TEST_CTRL_TCP_PORT", p5002.ToString());
    var runCtrlSrv = progT.GetMethod("RunHostControlServerAsync", sbf2)!;
    var runReplyWr = progT.GetMethod("RunControlReplyWriterAsync", sbf2)!;
    var sendReplyFn = progT.GetMethod("SendControlReply", sbf2)!;
    using var cts5002 = new System.Threading.CancellationTokenSource();
    var tSrv = (System.Threading.Tasks.Task)runCtrlSrv.Invoke(null, new object[] { cts5002.Token })!;
    var tWr = (System.Threading.Tasks.Task)runReplyWr.Invoke(null, new object[] { cts5002.Token })!;
    try {
        using var cli = new TcpClient();
        bool connOk = false;
        for (int tries = 0; tries < 40; tries++) {
            try { cli.Connect(IPAddress.Loopback, p5002); connOk = true; break; }
            catch { System.Threading.Thread.Sleep(50); }
        }
        if (!connOk) throw new Exception("5002 loopback tesztszerver nem indult el!");
        cli.ReceiveTimeout = 3000;
        using var ns = cli.GetStream();
        using var sr = new System.IO.StreamReader(ns, System.Text.Encoding.UTF8);
        byte[] cmds = System.Text.Encoding.UTF8.GetBytes("\nUNKNOWN_CMD\nFOCUS_HEAD bad\nSET_SCALE abc\nSPAWN_HEAD\nWAKE_ACTIVE\nFOCUS_HEAD 1\nSET_SCALE 150\nHOLLOW_TILE\n");
        ns.Write(cmds, 0, cmds.Length); ns.Flush();
        System.Threading.Thread.Sleep(150);
        sendReplyFn.Invoke(null, new object[] { "OPEN_HEAD 1 1920 1080 adobe-photoshop Photoshop" });
        string? reply = sr.ReadLine();
        if (reply != "OPEN_HEAD 1 1920 1080 adobe-photoshop Photoshop")
            throw new Exception($"Élő 5002 kétirányú válasz hiba: kapott='{reply}'");
        cli.Close();
        System.Threading.Thread.Sleep(150);
        using var cli2 = new TcpClient();
        bool conn2Ok = false;
        for (int tries = 0; tries < 40; tries++) { try { cli2.Connect(IPAddress.Loopback, p5002); conn2Ok = true; break; } catch { System.Threading.Thread.Sleep(50); } }
        if (!conn2Ok) throw new Exception("5002 szerver nem fogadott 2. kapcsolatot bontás után!");
        cli2.ReceiveTimeout = 3000;
        using var ns2 = cli2.GetStream();
        using var sr2 = new System.IO.StreamReader(ns2, System.Text.Encoding.UTF8);
        byte[] wake2 = System.Text.Encoding.UTF8.GetBytes("WAKE_ACTIVE\n");
        ns2.Write(wake2, 0, wake2.Length); ns2.Flush();
        System.Threading.Thread.Sleep(150);
        sendReplyFn.Invoke(null, new object[] { "CLOSE_HEAD 1" });
        string? reply2 = sr2.ReadLine();
        if (reply2 != "CLOSE_HEAD 1") throw new Exception($"Élő 5002 reconnect válasz hiba: kapott='{reply2}'");
    } finally {
        cts5002.Cancel();
        System.Threading.Tasks.Task.WhenAny(System.Threading.Tasks.Task.WhenAll(tSrv, tWr), System.Threading.Tasks.Task.Delay(1000)).Wait();
        Environment.SetEnvironmentVariable("SYMBIONT_TEST_CTRL_TCP_PORT", null);
    }
}

// 2C. Élő 5003 (Run64HzMemoryTelemetryAsync): valódi GlobalMemoryStatusEx -> 8B LE uint64 stream
{
    var sbf2 = System.Reflection.BindingFlags.Static | System.Reflection.BindingFlags.NonPublic;
    int p5003 = GetFreeTcpPort();
    using var mockHost5003 = new TcpListener(IPAddress.Loopback, p5003);
    mockHost5003.Start();
    Environment.SetEnvironmentVariable("SYMBIONT_TEST_MEM_TCP_PORT", p5003.ToString());
    var runMemFn = progT.GetMethod("Run64HzMemoryTelemetryAsync", sbf2)!;
    using var cts5003 = new System.Threading.CancellationTokenSource();
    var tMem = (System.Threading.Tasks.Task)runMemFn.Invoke(null, new object[] { cts5003.Token })!;
    try {
        var acceptTask = mockHost5003.AcceptTcpClientAsync();
        if (!acceptTask.Wait(4000)) throw new Exception("5003 telemetria kliens nem csatlakozott 4s alatt!");
        using var guestConn = acceptTask.Result;
        guestConn.ReceiveTimeout = 3000;
        using var ns = guestConn.GetStream();
        byte[] memBuf = new byte[8];
        int got = 0;
        while (got < 8) {
            int n = ns.Read(memBuf, got, 8 - got);
            if (n <= 0) throw new Exception("5003 stream korán lezárult!");
            got += n;
        }
        ulong freeBytes = BitConverter.ToUInt64(memBuf, 0);
        if (freeBytes < 64UL * 1024 * 1024 || freeBytes > 2048UL * 1024 * 1024 * 1024)
            throw new Exception($"5003 GlobalMemoryStatusEx érték tartományon kívül: {freeBytes}");
        // Host-oldali bontás szimulálása -> 5003 kliens automatikus újracsatlakozása
        guestConn.Close();
        var acceptTask2 = mockHost5003.AcceptTcpClientAsync();
        if (!acceptTask2.Wait(8000)) throw new Exception("5003 telemetria kliens nem csatlakozott újra 8s alatt bontás után!");
        using var guestConn2 = acceptTask2.Result;
        guestConn2.ReceiveTimeout = 3000;
        using var ns2_5003 = guestConn2.GetStream();
        byte[] memBuf2 = new byte[8];
        int got2 = 0;
        while (got2 < 8) {
            int n = ns2_5003.Read(memBuf2, got2, 8 - got2);
            if (n <= 0) throw new Exception("5003 újracsatlakozott stream korán lezárult!");
            got2 += n;
        }
        ulong freeBytes2 = BitConverter.ToUInt64(memBuf2, 0);
        if (freeBytes2 < 64UL * 1024 * 1024) throw new Exception($"5003 reconnect érték hibás: {freeBytes2}");
        Console.WriteLine($"OK Élő 5001(DoS+reconnect)/5002/5003(reconnect) loopback wire tesztek zöldek (5003 free={freeBytes2 / (1024 * 1024)} MiB)!");
    } finally {
        cts5003.Cancel();
        System.Threading.Tasks.Task.WhenAny(tMem, System.Threading.Tasks.Task.Delay(1000)).Wait();
        Environment.SetEnvironmentVariable("SYMBIONT_TEST_MEM_TCP_PORT", null);
    }
}

// 2D. Valódi AppEntry JSON szerializáció + StagedModes SETMODES parancsformátum runtime teszt (Reflection)
{
    var sbf2d = System.Reflection.BindingFlags.Static | System.Reflection.BindingFlags.NonPublic | System.Reflection.BindingFlags.Public;
    var appEntryT = typeof(InputPacket).Assembly.GetTypes().FirstOrDefault(t => t.Name == "AppEntry")
        ?? throw new Exception("AppEntry típus nem található a SymbiontGuestCore.dll-ben!");
    var appObj = Activator.CreateInstance(appEntryT, new object[] { "ps", "Adobe Photoshop", 10, @"W:\Adobe\Photoshop.exe" })!;
    string appJson = System.Text.Json.JsonSerializer.Serialize(new[] { appObj }, new System.Text.Json.JsonSerializerOptions { WriteIndented = true });
    using var jdoc = System.Text.Json.JsonDocument.Parse(appJson);
    var jitem = jdoc.RootElement[0];
    if (jitem.GetProperty("slug").GetString() != "ps" ||
        jitem.GetProperty("name").GetString() != "Adobe Photoshop" ||
        jitem.GetProperty("displayId").GetInt32() != 10 ||
        jitem.GetProperty("exec").GetString() != @"W:\Adobe\Photoshop.exe")
        throw new Exception($"AppEntry JSON szerződés eltérés: {appJson}");

    var stagedField = progT.GetField("StagedModes", sbf2d)
        ?? throw new Exception("StagedModes mező nem található a Program osztályban!");
    var stagedObj = (System.Collections.IEnumerable)stagedField.GetValue(null)!;
    var modes = stagedObj.Cast<object>().Select(x => x.ToString() ?? "").ToList();
    if (modes.Count == 0) throw new Exception("StagedModes üres!");
    foreach (var md in modes) {
        if (!System.Text.RegularExpressions.Regex.IsMatch(md, @"^\d+x\d+x\d+$"))
            throw new Exception($"Érvénytelen StagedModes formátum: '{md}'");
    }
    string setModesCmd = "SETMODES " + string.Join(",", modes);
    byte[] utf16 = System.Text.Encoding.Unicode.GetBytes(setModesCmd + "\0");
    if (utf16.Length < 20 || utf16[utf16.Length - 1] != 0 || utf16[utf16.Length - 2] != 0)
        throw new Exception("SETMODES UTF-16LE null-terminált payload hibás!");
    var extractIconFn = progT.GetMethod("ExtractHighResIcon", sbf2d)
        ?? throw new Exception("ExtractHighResIcon metódus nem található a Program osztályban!");
    string probeExe = System.IO.Path.Combine(Environment.SystemDirectory, "notepad.exe");
    var iconObj = extractIconFn.Invoke(null, new object[] { probeExe });
    if (iconObj == null) throw new Exception($"ExtractHighResIcon('{probeExe}') null-t adott vissza!");
    try {
        int iw = (int)iconObj.GetType().GetProperty("Width")!.GetValue(iconObj)!;
        int ih = (int)iconObj.GetType().GetProperty("Height")!.GetValue(iconObj)!;
        if (iw < 16 || ih < 16) throw new Exception($"ExtractHighResIcon érvénytelen méret: {iw}x{ih}");
    } finally { (iconObj as IDisposable)?.Dispose(); }

    string tmpAppDir = System.IO.Path.Combine(System.IO.Path.GetTempPath(), "symbiont-2d-apps-" + Guid.NewGuid().ToString("N"));
    System.IO.Directory.CreateDirectory(tmpAppDir);
    try {
        string tmpJ = System.IO.Path.Combine(tmpAppDir, "apps.json.tmp");
        string finJ = System.IO.Path.Combine(tmpAppDir, "apps.json");
        System.IO.File.WriteAllText(tmpJ, appJson, System.Text.Encoding.UTF8);
        System.IO.File.Move(tmpJ, finJ, overwrite: true);
        if (System.IO.File.Exists(tmpJ) || !System.IO.File.Exists(finJ))
            throw new Exception("Atomi apps.json.tmp -> apps.json csere sikertelen!");
        using var jdoc2 = System.Text.Json.JsonDocument.Parse(System.IO.File.ReadAllText(finJ, System.Text.Encoding.UTF8));
        if (jdoc2.RootElement[0].GetProperty("slug").GetString() != "ps")
            throw new Exception("apps.json visszaolvasás hibás!");
    } finally { System.IO.Directory.Delete(tmpAppDir, recursive: true); }

    // Valódi SymbiontGuestCore app-felderítő (apps.json író) metódus közvetlen Reflection hívása
    {
        var appMethodM = System.Text.RegularExpressions.Regex.Matches(
            coreSrc,
            @"(?:static\s+(?:async\s+)?(?:[\w<>\[\],\?\.]+\s+)+)(\w+)\s*\([^)]*\)\s*\{",
            System.Text.RegularExpressions.RegexOptions.Multiline
        );
        int appsIdx = coreSrc.IndexOf("apps.json", StringComparison.OrdinalIgnoreCase);
        string? scanMethodName = null;
        if (appsIdx > 0) {
            foreach (System.Text.RegularExpressions.Match mm in appMethodM) {
                if (mm.Index < appsIdx) scanMethodName = mm.Groups[1].Value;
            }
        }
        if (string.IsNullOrEmpty(scanMethodName) || scanMethodName == "Main") {
            var cand = progT.GetMethods(sbf2d).FirstOrDefault(m =>
                m.Name != "Main" && m.Name.Contains("App", StringComparison.OrdinalIgnoreCase) &&
                (m.Name.Contains("Sync", StringComparison.OrdinalIgnoreCase) ||
                 m.Name.Contains("Scan", StringComparison.OrdinalIgnoreCase) ||
                 m.Name.Contains("Discover", StringComparison.OrdinalIgnoreCase) ||
                 m.Name.Contains("Export", StringComparison.OrdinalIgnoreCase)));
            scanMethodName = cand?.Name;
        }
        if (string.IsNullOrEmpty(scanMethodName))
            throw new Exception("Nem található apps.json alkalmazás-felderítő metódus a SymbiontGuestCore.Program osztályban!");
        var scanMi = progT.GetMethod(scanMethodName, sbf2d)
            ?? throw new Exception($"Nem található metódus Reflectionnel: {scanMethodName}");
        string tmpU = System.IO.Path.Combine(System.IO.Path.GetTempPath(), "symbiont-2d-u-" + Guid.NewGuid().ToString("N"));
        string tmpW = System.IO.Path.Combine(System.IO.Path.GetTempPath(), "symbiont-2d-w-" + Guid.NewGuid().ToString("N"));
        string tmpUStage = System.IO.Path.Combine(tmpU, "SymbiontIcons");
        string psDirW = System.IO.Path.Combine(tmpW, "Adobe Photoshop 2026");
        System.IO.Directory.CreateDirectory(tmpUStage);
        System.IO.Directory.CreateDirectory(psDirW);
        System.IO.File.Copy(probeExe, System.IO.Path.Combine(psDirW, "Photoshop.exe"), overwrite: true);
        string startProg = System.IO.Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.StartMenu), "Programs");
        string commonProg = System.IO.Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.CommonStartMenu), "Programs");
        System.IO.Directory.CreateDirectory(startProg);
        System.IO.Directory.CreateDirectory(commonProg);
        string dummyLnk = System.IO.Path.Combine(startProg, "Adobe Photoshop 2026 CIProbe.lnk");
        string commonLnk = System.IO.Path.Combine(commonProg, "Adobe Photoshop 2026 CIProbe.lnk");
        bool mountedU = false, mountedW = false;
        try {
            if (!System.IO.Directory.Exists(@"U:\")) {
                var subP = System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo("subst.exe", $"U: \"{tmpU}\"") { UseShellExecute = false, CreateNoWindow = true })!;
                subP.WaitForExit(3000);
                mountedU = (subP.ExitCode == 0);
            }
            if (!System.IO.Directory.Exists(@"W:\")) {
                var subW = System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo("subst.exe", $"W: \"{tmpW}\"") { UseShellExecute = false, CreateNoWindow = true })!;
                subW.WaitForExit(3000);
                mountedW = (subW.ExitCode == 0);
            }
            string lnkTarget = mountedW ? @"W:\Adobe Photoshop 2026\Photoshop.exe" : System.IO.Path.Combine(psDirW, "Photoshop.exe");
            foreach (var lnkPath in new[] { dummyLnk, commonLnk }) {
                var mkLnk = System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo(
                    "powershell.exe",
                    $"-NoProfile -Command \"$w=New-Object -ComObject WScript.Shell;$s=$w.CreateShortcut('{lnkPath}');$s.TargetPath='{lnkTarget}';$s.Save()\""
                ) { UseShellExecute = false, CreateNoWindow = true })!;
                mkLnk.WaitForExit(5000);
            }
            var pars = scanMi.GetParameters();
            using var ctsScan = new System.Threading.CancellationTokenSource(2500);
            object?[] invokeArgs = pars.Length switch {
                0 => Array.Empty<object?>(),
                1 when pars[0].ParameterType == typeof(System.Threading.CancellationToken) => new object?[] { ctsScan.Token },
                1 when pars[0].ParameterType == typeof(string) => new object?[] { tmpUStage },
                _ => throw new Exception($"Nem támogatott szignatúra ({scanMethodName}): {string.Join(", ", pars.Select(p => p.ParameterType.Name))}"),
            };
            var resObj = scanMi.Invoke(null, invokeArgs);
            if (resObj is System.Threading.Tasks.Task tScan) {
                System.Threading.Tasks.Task.WhenAny(tScan, System.Threading.Tasks.Task.Delay(3000)).Wait();
                if (tScan.IsFaulted) throw tScan.Exception!.InnerException ?? tScan.Exception!;
            }
            string genApps = System.IO.Path.Combine(tmpUStage, "apps.json");
            if (!System.IO.File.Exists(genApps))
                throw new Exception($"Valódi {scanMethodName}() nem generált apps.json fájlt (W:\\Adobe Photoshop 2026\\Photoshop.exe + StartMenu .lnk mellett)!");
            using var jgen = System.Text.Json.JsonDocument.Parse(System.IO.File.ReadAllText(genApps, System.Text.Encoding.UTF8));
            if (jgen.RootElement.ValueKind != System.Text.Json.JsonValueKind.Array || jgen.RootElement.GetArrayLength() < 1)
                throw new Exception($"Valódi {scanMethodName}() üres vagy érvénytelen apps.json-t írt: {jgen.RootElement}");
            Console.WriteLine($"OK [2D.scan] Valódi {scanMethodName}() érvényes apps.json-t generált ({jgen.RootElement.GetArrayLength()} app)!");
            string handoffDir = System.IO.Path.GetFullPath("_win_scan_stage");
            if (System.IO.Directory.Exists(handoffDir)) System.IO.Directory.Delete(handoffDir, recursive: true);
            System.IO.Directory.CreateDirectory(handoffDir);
            foreach (var hf in System.IO.Directory.GetFiles(tmpUStage))
                System.IO.File.Copy(hf, System.IO.Path.Combine(handoffDir, System.IO.Path.GetFileName(hf)), overwrite: true);
        } finally {
            if (mountedW) { var unW = System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo("subst.exe", "W: /D") { UseShellExecute = false, CreateNoWindow = true }); unW?.WaitForExit(3000); }
            if (mountedU) { var unP = System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo("subst.exe", "U: /D") { UseShellExecute = false, CreateNoWindow = true }); unP?.WaitForExit(3000); }
            try { if (System.IO.File.Exists(dummyLnk)) System.IO.File.Delete(dummyLnk); } catch { }
            try { if (System.IO.File.Exists(commonLnk)) System.IO.File.Delete(commonLnk); } catch { }
            try { if (System.IO.Directory.Exists(tmpW)) System.IO.Directory.Delete(tmpW, recursive: true); } catch { }
            try { if (System.IO.Directory.Exists(tmpU)) System.IO.Directory.Delete(tmpU, recursive: true); } catch { }
        }
    }
    Console.WriteLine($"OK [2D] AppEntry JSON + atomic apps.json + ExtractHighResIcon(notepad.exe) + StagedModes ({modes.Count} mód -> '{setModesCmd}') zöld!");
}

Console.WriteLine("OK Windows natív ABI, multi-head reflow (0/2560/4480), élő 5001/5002/5003 wire és PT_PEN matek tesztek zöldek!");
