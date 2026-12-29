// Developer tooling only. No global window enumeration, desktop switch or physical input.
// A harness can call Run with its own explicit, isolated environment and launch command.
// There is deliberately no attach-by-PID or capture-an-arbitrary-HWND entry point.
using System;
using System.Collections;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

public sealed class PiWebProbe
{
    public int RootPid, WindowPid, Width, Height, MonitorDpi, LayoutDpi, Radius;
    public bool ForcedCleanup;
    bool preview;
    public int Cycles, MouseMessages, GdiObjectsBefore, GdiObjectsAfter;
    public int GdiObjectDelta { get { return GdiObjectsAfter - GdiObjectsBefore; } }

    const string WindowClass = "PiWebLauncherModernWindow_v2";
    const uint WaitTimeout = 258;
    IntPtr job, desktop, owner, window;
    uint windowThread;
    Exception failure;

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct Startup {
        public int size;
        public string reserved, desktop, title;
        public int x, y, width, height, cols, rows, fill, flags;
        public short show, reserved2;
        public IntPtr bytes, input, output, error;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct ProcessInfo { public IntPtr process, thread; public int pid, tid; }
    [StructLayout(LayoutKind.Sequential)]
    struct JobLimits {
        public long processTime, jobTime;
        public uint flags;
        public UIntPtr minSet, maxSet;
        public uint active;
        public UIntPtr affinity;
        public uint priority, scheduling;
        public ulong read, write, other, readBytes, writeBytes, otherBytes;
        public UIntPtr processMem, jobMem, peakProcess, peakJob;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct Accounting {
        public long user, kernel, periodUser, periodKernel;
        public uint faults, total, active, terminated;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct Rect { public int left, top, right, bottom; }
    delegate bool EnumProc(IntPtr hwnd, IntPtr data);
    [DllImport("kernel32", SetLastError=true)] static extern IntPtr CreateJobObjectW(IntPtr attr, IntPtr name);
    [DllImport("kernel32", SetLastError=true)] static extern bool SetInformationJobObject(IntPtr job, int cls, ref JobLimits limits, int size);
    [DllImport("kernel32", SetLastError=true)] static extern bool QueryInformationJobObject(IntPtr job, int cls, out Accounting info, int size, IntPtr len);
    [DllImport("kernel32", SetLastError=true, CharSet=CharSet.Unicode)] static extern bool CreateProcessW(string exe, StringBuilder command, IntPtr pa, IntPtr ta, bool inherit, uint flags, string env, string cwd, ref Startup si, out ProcessInfo pi);
    [DllImport("kernel32", SetLastError=true)] static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
    [DllImport("kernel32", SetLastError=true)] static extern bool IsProcessInJob(IntPtr process, IntPtr job, out bool member);
    [DllImport("kernel32", SetLastError=true)] static extern bool TerminateProcess(IntPtr process, uint status);
    [DllImport("kernel32", SetLastError=true)] static extern bool TerminateJobObject(IntPtr job, uint status);
    [DllImport("kernel32", SetLastError=true)] static extern uint ResumeThread(IntPtr thread);
    [DllImport("kernel32", SetLastError=true)] static extern IntPtr OpenProcess(uint access, bool inherit, int pid);
    [DllImport("kernel32")] static extern uint WaitForSingleObject(IntPtr handle, int ms);
    [DllImport("kernel32")] static extern bool CloseHandle(IntPtr handle);
    [DllImport("user32", SetLastError=true, CharSet=CharSet.Unicode)] static extern IntPtr CreateDesktopW(string name, IntPtr device, IntPtr mode, int flags, uint access, IntPtr attr);
    [DllImport("user32", SetLastError=true)] static extern bool SetThreadDesktop(IntPtr desk);
    [DllImport("user32")] static extern bool CloseDesktop(IntPtr desk);
    [DllImport("user32", SetLastError=true)] static extern IntPtr SetThreadDpiAwarenessContext(IntPtr level);
    [DllImport("user32")] static extern bool EnumDesktopWindows(IntPtr desk, EnumProc callback, IntPtr data);
    [DllImport("user32")] static extern uint GetWindowThreadProcessId(IntPtr hwnd, out int pid);
    [DllImport("user32", CharSet=CharSet.Unicode)] static extern int GetClassNameW(IntPtr hwnd, StringBuilder name, int length);
    [DllImport("user32")] static extern IntPtr GetClassLongPtrW(IntPtr hwnd, int index);
    [DllImport("user32")] static extern int GetClassLongW(IntPtr hwnd, int index);
    [DllImport("user32")] static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32")] static extern bool IsZoomed(IntPtr hwnd);
    [DllImport("user32")] static extern int GetDpiForWindow(IntPtr hwnd);
    [DllImport("user32", SetLastError=true)] static extern bool GetWindowRect(IntPtr hwnd, out Rect bounds);
    [DllImport("user32", SetLastError=true)] static extern bool SetWindowPos(IntPtr hwnd, IntPtr after, int x, int y, int width, int height, int flags);
    [DllImport("user32", SetLastError=true)] static extern IntPtr SendMessageTimeoutW(IntPtr hwnd, uint msg, IntPtr w, IntPtr l, uint flags, uint timeout, out IntPtr result);
    [DllImport("user32", SetLastError=true)] static extern bool PostMessageW(IntPtr hwnd, uint msg, IntPtr w, IntPtr l);
    [DllImport("user32", SetLastError=true)] static extern int GetGuiResources(IntPtr process, int kind);
    [DllImport("user32", SetLastError=true)] static extern bool PrintWindow(IntPtr hwnd, IntPtr hdc, int flags);
    [DllImport("user32")] static extern int GetWindowRgn(IntPtr hwnd, IntPtr region);
    [DllImport("gdi32")] static extern IntPtr CreateRoundRectRgn(int left, int top, int right, int bottom, int w, int h);
    [DllImport("gdi32")] static extern bool EqualRgn(IntPtr a, IntPtr b);
    [DllImport("gdi32")] static extern bool PtInRegion(IntPtr region, int x, int y);
    [DllImport("gdi32")] static extern bool DeleteObject(IntPtr obj);

    static void Check(bool ok, string operation)
    {
        if (!ok) throw new Win32Exception(Marshal.GetLastWin32Error(), operation);
    }

    void Launch(string exe, string args, string cwd, IDictionary environment, string name)
    {
        var entries = new List<string>();
        foreach (DictionaryEntry pair in environment) entries.Add(pair.Key + "=" + pair.Value);
        entries.Sort(StringComparer.OrdinalIgnoreCase);
        var si = new Startup { size = Marshal.SizeOf(typeof(Startup)), desktop = name };
        ProcessInfo child;
        // Suspend before assignment. Even a venv stub or a onefile parent that
        // immediately launches another process cannot outrun the job boundary.
        Check(CreateProcessW(exe, new StringBuilder("\"" + exe + "\" " + args),
            IntPtr.Zero, IntPtr.Zero, false, 0x08000404, // NO_WINDOW | UNICODE_ENVIRONMENT | SUSPENDED
            String.Join("\0", entries) + "\0\0", cwd, ref si, out child), "CreateProcess");
        try {
            RootPid = child.pid;
            if (!AssignProcessToJobObject(job, child.process)) {
                int error = Marshal.GetLastWin32Error();
                TerminateProcess(child.process, 1);  // exact suspended process handle, never a PID
                throw new Win32Exception(error, "Could not isolate preview process");
            }
            Check(ResumeThread(child.thread) != UInt32.MaxValue, "ResumeThread");
        } finally {
            CloseHandle(child.thread);
            CloseHandle(child.process);
        }
    }

    bool Alive()
    {
        Accounting account;
        Check(QueryInformationJobObject(job, 1, out account, Marshal.SizeOf(typeof(Accounting)),
            IntPtr.Zero), "QueryInformationJobObject");
        return account.active != 0;
    }

    bool WaitForExit(int milliseconds)
    {
        var timer = Stopwatch.StartNew();
        while (Alive()) {
            if (timer.ElapsedMilliseconds >= milliseconds) return false;
            Thread.Sleep(25);
        }
        return true;
    }

    bool Find(IntPtr hwnd, IntPtr unused)
    {
        int pid;
        uint thread = GetWindowThreadProcessId(hwnd, out pid);
        if (thread == 0 || !IsWindowVisible(hwnd)) return true;
        IntPtr process = OpenProcess(0x100400, false, pid);  // SYNCHRONIZE | QUERY_INFORMATION
        if (process == IntPtr.Zero) return true;
        bool member;
        var name = new StringBuilder(128);
        if (IsProcessInJob(process, job, out member) && member &&
            GetClassNameW(hwnd, name, name.Capacity) != 0 && name.ToString() == WindowClass) {
            owner = process;
            WindowPid = pid;
            windowThread = thread;
            window = hwnd;
            return false;
        }
        CloseHandle(process);
        return true;
    }

    bool OwnsWindow()
    {
        int pid;
        return owner != IntPtr.Zero && WaitForSingleObject(owner, 0) == WaitTimeout &&
            GetWindowThreadProcessId(window, out pid) == windowThread && pid == WindowPid;
    }

    IntPtr Target()
    {
        if (!OwnsWindow()) throw new InvalidOperationException("Preview window was destroyed or replaced.");
        return window;
    }

    IntPtr Send(uint message, int w, int l)
    {
        IntPtr result;
        Check(SendMessageTimeoutW(Target(), message, (IntPtr)w, (IntPtr)l,
            0x22, 2000, out result) != IntPtr.Zero, "Window did not answer message " + message);
        return result;
    }

    int Scale(int units) { return (int)Math.Round(units * LayoutDpi / 96.0); }

    void Prepare(int width, int height, int dpi, bool maximize)
    {
        while (window == IntPtr.Zero) {
            if (!Alive()) throw new InvalidOperationException("Preview exited before creating a window.");
            EnumDesktopWindows(desktop, Find, IntPtr.Zero);
            if (window == IntPtr.Zero) Thread.Sleep(40);
        }
        Send(0, 0, 0);
        MonitorDpi = GetDpiForWindow(Target());
        Check(MonitorDpi > 0, "GetDpiForWindow");
        LayoutDpi = dpi == 0 ? MonitorDpi : dpi;
        if (maximize) Send(0x112, 0xf030, 0);  // WM_SYSCOMMAND, SC_MAXIMIZE
        if (width > 0)
            Check(SetWindowPos(Target(), IntPtr.Zero, 0, 0, Scale(width), Scale(height),
                0x0016), "SetWindowPos"); // NOMOVE | NOZORDER | NOACTIVATE
        Thread.Sleep(800); // settle queued preview data, layout and first paint
        Send(0, 0, 0);
        Rect rect;
        Check(GetWindowRect(Target(), out rect), "GetWindowRect");
        Width = rect.right - rect.left;
        Height = rect.bottom - rect.top;
        if (Width < 100 || Height < 100 || (long)Width * Height > 36000000 ||
            maximize != IsZoomed(Target()) ||
            (width > 0 && (Width != Scale(width) || Height != Scale(height))))
            throw new InvalidOperationException("Unexpected window size or maximize state: " + Width + "x" + Height);
    }

    void Hover()
    {
        int w = (int)Math.Round(Width * 96.0 / LayoutDpi);
        int h = (int)Math.Round(Height * 96.0 / LayoutDpi);
        var points = w < 700 ? new int[,] {
            {260,58},{260,116},{70,284},{176,284},{310,284},{425,284},{450,24},{482,24}
        } : new int[,] {
            {90,96},{90,144},{90,192},{90,240},{w-100,h-57},{w-230,h-57},{w-115,24},{w-23,24}
        };
        GdiObjectsBefore = GetGuiResources(owner, 0);
        Check(GdiObjectsBefore > 0, "GetGuiResources(before)");
        for (int n = 0; n < Cycles; n++) {
            for (int i = 0; i < points.GetLength(0); i++)
                Send(0x200, 0, (Scale(points[i,1]) << 16) | Scale(points[i,0]));
            Send(0x2a3, 0, 0);
            MouseMessages += points.GetLength(0) + 1;
            Thread.Sleep(1); // let WM_PAINT and timers run too
        }
        Thread.Sleep(500);
        Send(0, 0, 0);
        GdiObjectsAfter = GetGuiResources(owner, 0);
        Check(GdiObjectsAfter > 0, "GetGuiResources(after)");
    }

    static void Save(Bitmap image, string file)
    {
        Directory.CreateDirectory(Path.GetDirectoryName(file));
        image.Save(file, ImageFormat.Png);
    }

    void Capture(string file, string icon)
    {
        using (var rgb = new Bitmap(Width, Height, PixelFormat.Format32bppRgb))
        using (var rgba = new Bitmap(Width, Height, PixelFormat.Format32bppArgb)) {
            using (var g = Graphics.FromImage(rgb)) {
                IntPtr dc = g.GetHdc();
                try { Check(PrintWindow(Target(), dc, 2), "PrintWindow"); }
                finally { g.ReleaseHdc(dc); }
            }
            // GDI leaves the reserved byte unspecified, including on native EDITs.
            // Convert opaque RGB first. Never key out black or white pixels.
            using (var g = Graphics.FromImage(rgba)) g.DrawImageUnscaled(rgb, 0, 0);
            int samples = 0, black = 0, min = 765, max = 0;
            var colors = new HashSet<int>();
            for (int y = 5; y < Height; y += 6)
                for (int x = 5; x < Width; x += 6) {
                    var color = rgba.GetPixel(x, y);
                    colors.Add(color.ToArgb());
                    int sum = color.R + color.G + color.B;
                    min = Math.Min(min, sum);
                    max = Math.Max(max, sum);
                    if (sum < 12) black++;
                    samples++;
                }
            if (colors.Count < 16 || max - min < 96 || black * 5 > samples)
                throw new InvalidOperationException("PrintWindow returned a blank or incomplete frame.");
            MaskCorners(rgba);
            if (!String.IsNullOrEmpty(icon)) {
                IntPtr handle = Send(0x7f, 1, 0); // WM_GETICON, ICON_BIG
                // The workbench registers its icon on the window class and
                // therefore need not have a per-window WM_SETICON override.
                if (handle == IntPtr.Zero)
                    handle = IntPtr.Size == 8 ? GetClassLongPtrW(Target(), -14)
                        : (IntPtr)GetClassLongW(Target(), -14); // GCLP_HICON
                if (handle == IntPtr.Zero) throw new InvalidOperationException("No window icon.");
                using (var native = Icon.FromHandle(handle))
                using (var bitmap = native.ToBitmap()) Save(bitmap, icon);
            }
            Target();
            Save(rgba, file);
        }
    }

    void MaskCorners(Bitmap image)
    {
        IntPtr region = CreateRoundRectRgn(0, 0, 1, 1, 0, 0);
        Check(region != IntPtr.Zero, "CreateRoundRectRgn");
        try {
            int kind = GetWindowRgn(Target(), region);
            if (IsZoomed(Target())) {
                // No custom region, or a region that contains all four corners.
                if (kind != 0 && !(PtInRegion(region, 0, 0) && PtInRegion(region, Width-1, 0) &&
                    PtInRegion(region, 0, Height-1) && PtInRegion(region, Width-1, Height-1)))
                    throw new InvalidOperationException("Maximized preview has clipped corners.");
                return;
            }
            if (kind != 3) // COMPLEXREGION
                throw new InvalidOperationException("Missing rounded window region.");
            // Match the full region, including the right/bottom convention.
            // The compact 2.1 preview scaled a diameter of 20 by UI_SCALE=0.93
            // and monitor DPI. It did not understand simulated layout DPI.
            int legacyDiameter = (int)Math.Round(20 * 0.93 * MonitorDpi / 96);
            foreach (int diameter in new int[] { 2 * Scale(24), legacyDiameter }) {
                IntPtr shape = CreateRoundRectRgn(0, 0, Width + 1, Height + 1, diameter, diameter);
                Check(shape != IntPtr.Zero, "CreateRoundRectRgn");
                try { if (EqualRgn(shape, region)) { Radius = (diameter + 1) / 2; break; } }
                finally { DeleteObject(shape); }
            }
            if (Radius == 0)
                throw new InvalidOperationException("Window region did not match the requested workbench DPI.");
            for (int y = 0; y < Radius; y++)
                for (int x = 0; x < Radius; x++) {
                    int covered = 0;
                    // Integrate a circle over one pixel with an 8x8 subpixel grid.
                    for (int j = 1; j < 16; j += 2)
                        for (int i = 1; i < 16; i += 2) {
                            int dx = (Radius-x)*16-i, dy = (Radius-y)*16-j;
                            if (dx*dx + dy*dy <= Radius*Radius*256) covered++;
                        }
                    int alpha = (covered * 255 + 32) / 64;
                    for (int corner = 0; corner < 4; corner++) {
                        int sx = (corner & 1) == 0 ? 1 : -1, sy = corner < 2 ? 1 : -1;
                        int px = sx == 1 ? x : Width-1-x, py = sy == 1 ? y : Height-1-y;
                        if (alpha == 0) {
                            image.SetPixel(px, py, Color.FromArgb(0));
                            continue;
                        }
                        // Where GDI's binary region did not paint a fractional
                        // sample, extend the adjacent frame color, never the matte.
                        int inset = PtInRegion(region, px, py) ? 0 : 1;
                        if (alpha != 255 || inset != 0)
                            image.SetPixel(px, py, Color.FromArgb(alpha,
                                image.GetPixel(px + sx*inset, py + sy*inset)));
                    }
                }
        } finally { DeleteObject(region); }
    }

    void Probe(int width, int height, int dpi, bool maximize, string file, string icon)
    {
        try {
            Check(SetThreadDesktop(desktop), "SetThreadDesktop");
            Check(SetThreadDpiAwarenessContext((IntPtr)(-4)) != IntPtr.Zero, "Per-monitor DPI");
            Prepare(width, height, dpi, maximize);
            if (Cycles > 0) Hover();
            else Capture(file, icon);
        } catch (Exception ex) { failure = ex; }
        finally {
            if (OwnsWindow() && PostMessageW(window, 0x10, IntPtr.Zero, IntPtr.Zero)
                && preview && LayoutDpi > 0 && Width >= Scale(700)) {
                // A running/busy workbench opens an exit prompt focused on
                // Cancel. Confirm in this synthetic preview only. Let the
                // onefile parent remove its own extracted DLLs before exiting.
                Thread.Sleep(150);
                if (OwnsWindow()) PostMessageW(window, 0x100, (IntPtr)9, IntPtr.Zero);  // Tab
                if (OwnsWindow()) PostMessageW(window, 0x100, (IntPtr)13, IntPtr.Zero); // Enter
            }
            if (owner != IntPtr.Zero) CloseHandle(owner);
        }
    }

    public static PiWebProbe Run(string exe, string args, string cwd, IDictionary environment,
        int seconds, int width, int height, int dpi, bool maximize, int cycles, string file, string icon)
    {
        var probe = new PiWebProbe { Cycles = cycles };
        probe.preview = (string)environment["PIWEB_LAUNCHER_UI_PREVIEW"] == "1";
        string name = "PiWebProbe_" + Guid.NewGuid().ToString("N");
        probe.desktop = CreateDesktopW(name, IntPtr.Zero, IntPtr.Zero, 0, 0x1ff, IntPtr.Zero);
        Check(probe.desktop != IntPtr.Zero, "CreateDesktop");
        try {
            probe.job = CreateJobObjectW(IntPtr.Zero, IntPtr.Zero);
            Check(probe.job != IntPtr.Zero, "CreateJobObject");
            var limits = new JobLimits { flags = 0x2000 }; // KILL_ON_JOB_CLOSE
            Check(SetInformationJobObject(probe.job, 9, ref limits, Marshal.SizeOf(limits)),
                "SetInformationJobObject");
            probe.Launch(exe, args, cwd, environment, name);
            // PrintWindow has no timeout and may synchronously enter the target.
            // Its caller lives on the private desktop, never on the input desktop.
            var worker = new Thread(() => probe.Probe(width, height, dpi, maximize, file, icon));
            worker.IsBackground = true;
            worker.Start();
            if (!worker.Join(TimeSpan.FromSeconds(seconds))) {
                Check(TerminateJobObject(probe.job, 1), "Terminate preview on timeout");
                worker.Join(2000);
                throw new TimeoutException("Timed out waiting for the isolated PiWeb window.");
            }
            if (probe.failure != null) throw probe.failure;
            probe.WaitForExit(5000);
            return probe;
        } finally {
            if (probe.job != IntPtr.Zero) {
                try {
                    if (probe.Alive()) {
                        probe.ForcedCleanup = true;
                        Check(TerminateJobObject(probe.job, 1), "Terminate preview descendants");
                        if (!probe.WaitForExit(5000))
                            throw new TimeoutException("Preview job still active for root PID " + probe.RootPid);
                    }
                } finally { CloseHandle(probe.job); }
            }
            CloseDesktop(probe.desktop);
        }
    }
}
