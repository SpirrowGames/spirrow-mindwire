// M-9h launcher (experiment only; thread T-agent-context-redaction-and-post-chokepoint,
// msg-12283 / msg-12285 / msg-12287 / msg-12289, Einstein's go msg-12290).
//
// Built at test/experiment time with the .NET Framework csc (C# 5), never committed as a binary.
// It is pointed at by the SDK's ``cli_path`` in E1..E6 and run directly in E0. It does, in order:
//
//   1. CreateJobObject with NULL security attributes (the job handle is NOT inheritable) and
//      JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE (never lifted in this experiment, msg-12285 Obj-31-1 cut).
//   2. AssignProcessToJobObject(self) and read the monotonic clock (t_job).
//   3. Read the clock again (t_spawn) and CreateProcess the target with bInheritHandles and a
//      PROC_THREAD_ATTRIBUTE_HANDLE_LIST holding only the standard handles (msg-12285 Obj-31-2),
//      so the job, CLI and record-file handles never reach the CLI.
//   4. Close its own standard handles so it never holds a pipe end open (msg-12283 Obj-30-4).
//   5. Write the record (nonce, pids, the two handle values, t_job, t_spawn) to a temp file and
//      rename it to record-<nonce>.json (msg-12283 Obj-30-2). It keeps the CLI and job handles open
//      until it exits, so a session may duplicate them from the launcher's process handle.
//   6. Watchdog (msg-12289): one loop; each pass first looks for ack-<nonce>, THEN reads the
//      clock t; t >= deadline -> expiry, whether or not an ack exists; else an ack -> accept and
//      write accepted-<nonce>.json (nonce, t) by rename; else sleep and repeat.
//      Expiry: TerminateJobObject(job, EXIT_EXPIRED); that terminates this launcher too
//      (msg-12287 Obj-32-1). If the call fails the launcher exits EXIT_TERMINATE_FAILED and its
//      job handle is released by the exit.
//   7. After accept: wait for the CLI and exit with its exit code.
//
// Configuration comes from the environment (the SDK passes ``env`` through):
//   M9H_DIR, M9H_NONCE, M9H_TARGET, M9H_TARGET_ARGS (a command-line fragment inserted verbatim
//   after the target), M9H_ACK_TIMEOUT_MS (default 10000), M9H_TEST_FAIL_TERMINATE=1 (inject a
//   TerminateJobObject failure), M9H_TEST_FAIL=job_create|job_assign (inject those failures; no
//   CLI is started), M9H_SELFTEST=1 (run the decision-loop scenarios on an injected
//   clock and print them; nothing is launched).
// Records carry pids, handle values, the nonce and clock readings only (C-42).

using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

public static class M9hLauncher
{
    public const int EXIT_CONFIG = 0xE0D0;
    public const int EXIT_JOB_CREATE = 0xE0D1;
    public const int EXIT_JOB_ASSIGN = 0xE0D2;
    public const int EXIT_SPAWN = 0xE0D3;
    public const int EXIT_RECORD = 0xE0D4;
    public const int EXIT_EXPIRED = 0xE0D9;
    public const int EXIT_TERMINATE_FAILED = 0xE0DA;

    // ------------------------------------------------------------------ Win32

    const uint JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000;
    const int JobObjectExtendedLimitInformation = 9;
    const int STARTF_USESTDHANDLES = 0x100;
    const uint EXTENDED_STARTUPINFO_PRESENT = 0x80000;
    const uint HANDLE_FLAG_INHERIT = 1;
    const int STD_INPUT_HANDLE = -10, STD_OUTPUT_HANDLE = -11, STD_ERROR_HANDLE = -12;
    const uint INFINITE = 0xFFFFFFFF;
    static readonly IntPtr PROC_THREAD_ATTRIBUTE_HANDLE_LIST = (IntPtr)0x20002;

    [StructLayout(LayoutKind.Sequential)]
    struct JOBOBJECT_BASIC_LIMIT_INFORMATION
    {
        public long PerProcessUserTimeLimit;
        public long PerJobUserTimeLimit;
        public uint LimitFlags;
        public UIntPtr MinimumWorkingSetSize;
        public UIntPtr MaximumWorkingSetSize;
        public uint ActiveProcessLimit;
        public UIntPtr Affinity;
        public uint PriorityClass;
        public uint SchedulingClass;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct IO_COUNTERS
    {
        public ulong ReadOperationCount, WriteOperationCount, OtherOperationCount;
        public ulong ReadTransferCount, WriteTransferCount, OtherTransferCount;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct JOBOBJECT_EXTENDED_LIMIT_INFORMATION
    {
        public JOBOBJECT_BASIC_LIMIT_INFORMATION BasicLimitInformation;
        public IO_COUNTERS IoInfo;
        public UIntPtr ProcessMemoryLimit, JobMemoryLimit, PeakProcessMemoryUsed, PeakJobMemoryUsed;
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct STARTUPINFO
    {
        public int cb;
        public IntPtr lpReserved, lpDesktop, lpTitle;
        public int dwX, dwY, dwXSize, dwYSize, dwXCountChars, dwYCountChars, dwFillAttribute, dwFlags;
        public short wShowWindow, cbReserved2;
        public IntPtr lpReserved2, hStdInput, hStdOutput, hStdError;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct STARTUPINFOEX
    {
        public STARTUPINFO StartupInfo;
        public IntPtr lpAttributeList;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct PROCESS_INFORMATION
    {
        public IntPtr hProcess, hThread;
        public int dwProcessId, dwThreadId;
    }

    [DllImport("kernel32", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern IntPtr CreateJobObject(IntPtr sa, string name);
    [DllImport("kernel32", SetLastError = true)]
    static extern bool SetInformationJobObject(IntPtr job, int cls, ref JOBOBJECT_EXTENDED_LIMIT_INFORMATION info, uint size);
    [DllImport("kernel32", SetLastError = true)]
    static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
    [DllImport("kernel32", SetLastError = true)]
    static extern bool TerminateJobObject(IntPtr job, uint exitCode);
    [DllImport("kernel32")]
    static extern IntPtr GetCurrentProcess();
    [DllImport("kernel32", SetLastError = true)]
    static extern IntPtr GetStdHandle(int which);
    [DllImport("kernel32", SetLastError = true)]
    static extern bool SetHandleInformation(IntPtr h, uint mask, uint flags);
    [DllImport("kernel32", SetLastError = true)]
    static extern bool CloseHandle(IntPtr h);
    [DllImport("kernel32", SetLastError = true)]
    static extern bool InitializeProcThreadAttributeList(IntPtr list, int count, int flags, ref IntPtr size);
    [DllImport("kernel32", SetLastError = true)]
    static extern bool UpdateProcThreadAttribute(IntPtr list, uint flags, IntPtr attr, IntPtr value, IntPtr size, IntPtr prev, IntPtr retSize);
    [DllImport("kernel32")]
    static extern void DeleteProcThreadAttributeList(IntPtr list);
    [DllImport("kernel32", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern bool CreateProcess(string app, StringBuilder cmd, IntPtr pa, IntPtr ta, bool inherit,
        uint flags, IntPtr env, string cwd, ref STARTUPINFOEX si, out PROCESS_INFORMATION pi);
    [DllImport("kernel32", SetLastError = true)]
    static extern uint WaitForSingleObject(IntPtr h, uint ms);
    [DllImport("kernel32", SetLastError = true)]
    static extern bool GetExitCodeProcess(IntPtr h, out uint code);

    // ------------------------------------------------------------------ the decision loop

    public enum Outcome { Accept, Expire }

    /// <summary>msg-12289: look for the ack first, then read the clock; t &gt;= deadline is
    /// expiry whether or not the ack exists; an ack with t &lt; deadline is accepted.</summary>
    public static Outcome Watch(Func<bool> ackExists, Func<long> clock, long deadline, Action sleep, out long t)
    {
        while (true)
        {
            bool ack = ackExists();
            t = clock();
            if (t >= deadline) return Outcome.Expire;
            if (ack) return Outcome.Accept;
            sleep();
        }
    }

    // A scripted scenario on an injected clock: the k-th ack look returns acks[k], the k-th clock
    // read returns clocks[k]. Prints "<name> outcome=<Accept|Expire> t=<t> looks=<n>".
    static void Scenario(string name, bool[] acks, long[] clocks, long deadline)
    {
        int a = 0, c = 0;
        long t;
        Outcome o = Watch(
            delegate { return acks[Math.Min(a++, acks.Length - 1)]; },
            delegate { return clocks[Math.Min(c++, clocks.Length - 1)]; },
            deadline, delegate { }, out t);
        Console.Out.WriteLine(name + " outcome=" + o + " t=" + t + " looks=" + a);
    }

    static int SelfTest()
    {
        const long D = 10000;
        // Obj-34-1: the ack exists AND the clock read after the look is before the deadline.
        Scenario("ack_present_t_before_deadline", new[] { true }, new[] { D - 1 }, D);
        // t == deadline with an ack present: expiry.
        Scenario("ack_present_t_equals_deadline", new[] { true }, new[] { D }, D);
        // Einstein msg-12288 order: no ack at 9.99 s; ack placed at 10.10 s; next look at 10.20 s.
        Scenario("ack_after_deadline_before_next_look", new[] { false, true }, new[] { D - 10, D + 20 }, D);
        // Expiry decided first; an ack placed afterwards is never looked at (one look only).
        Scenario("expiry_decided_then_ack_placed", new[] { false, true }, new[] { D, D + 1 }, D);
        // The ack arrives first, at a look whose clock read is still before the deadline.
        Scenario("ack_first_t_before_deadline", new[] { false, true }, new[] { D - 500, D - 400 }, D);
        Console.Out.Flush();
        return 0;
    }

    // ------------------------------------------------------------------ helpers

    static string Env(string k) { return Environment.GetEnvironmentVariable(k); }

    // Windows command-line quoting (CommandLineToArgvW rules).
    static string Quote(string a)
    {
        if (a.Length > 0 && a.IndexOfAny(new[] { ' ', '\t', '"' }) < 0) return a;
        var sb = new StringBuilder("\"");
        int bs = 0;
        foreach (char ch in a)
        {
            if (ch == '\\') { bs++; continue; }
            if (ch == '"') { sb.Append('\\', bs * 2 + 1); sb.Append('"'); bs = 0; continue; }
            sb.Append('\\', bs); bs = 0; sb.Append(ch);
        }
        sb.Append('\\', bs * 2);
        sb.Append('"');
        return sb.ToString();
    }

    // Original command line minus our own argv[0], kept verbatim.
    static string TailOfCommandLine()
    {
        string cl = Environment.CommandLine;
        int i = 0;
        if (cl.Length > 0 && cl[0] == '"') { i = cl.IndexOf('"', 1); i = i < 0 ? cl.Length : i + 1; }
        else { while (i < cl.Length && cl[i] != ' ' && cl[i] != '\t') i++; }
        return cl.Substring(i).TrimStart(' ', '\t');
    }

    static void WriteByRename(string dir, string name, string body)
    {
        string tmp = Path.Combine(dir, name + ".tmp");
        File.WriteAllText(tmp, body, new UTF8Encoding(false));
        File.Move(tmp, Path.Combine(dir, name));
    }

    // ------------------------------------------------------------------ main

    public static int Main()
    {
        if (Env("M9H_SELFTEST") == "1") return SelfTest();
        string dir = Env("M9H_DIR"), nonce = Env("M9H_NONCE"), target = Env("M9H_TARGET");
        if (string.IsNullOrEmpty(dir) || string.IsNullOrEmpty(nonce) || string.IsNullOrEmpty(target)
            || !Directory.Exists(dir))
            return EXIT_CONFIG;
        long timeoutMs = 10000;
        string tms = Env("M9H_ACK_TIMEOUT_MS");
        if (!string.IsNullOrEmpty(tms)) timeoutMs = long.Parse(tms);

        // 1. job: NULL security attributes -> the handle is not inheritable
        // M9H_TEST_FAIL=job_create / job_assign injects those failures (E5, msg-12281 Obj-29-5):
        // both return before any CreateProcess, so no CLI ever starts on them.
        string fail = Env("M9H_TEST_FAIL") ?? "";
        IntPtr job = fail == "job_create" ? IntPtr.Zero : CreateJobObject(IntPtr.Zero, null);
        if (job == IntPtr.Zero) return EXIT_JOB_CREATE;
        var info = new JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if (!SetInformationJobObject(job, JobObjectExtendedLimitInformation, ref info,
                (uint)Marshal.SizeOf(typeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION))))
        { CloseHandle(job); return EXIT_JOB_CREATE; }

        // 2. self into the job, before any child exists
        if (fail == "job_assign" || !AssignProcessToJobObject(job, GetCurrentProcess()))
        { CloseHandle(job); return EXIT_JOB_ASSIGN; }
        long tJob = Stopwatch.GetTimestamp();

        // 3. the target, inheriting only the standard handles
        var std = new List<IntPtr>();
        var si = new STARTUPINFOEX();
        si.StartupInfo.cb = Marshal.SizeOf(typeof(STARTUPINFOEX));
        si.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
        si.StartupInfo.hStdInput = GetStdHandle(STD_INPUT_HANDLE);
        si.StartupInfo.hStdOutput = GetStdHandle(STD_OUTPUT_HANDLE);
        si.StartupInfo.hStdError = GetStdHandle(STD_ERROR_HANDLE);
        foreach (IntPtr h in new[] { si.StartupInfo.hStdInput, si.StartupInfo.hStdOutput, si.StartupInfo.hStdError })
        {
            if (h == IntPtr.Zero || h == (IntPtr)(-1) || std.Contains(h)) continue;
            // A valid standard handle that cannot be made inheritable is refused before any CLI
            // exists: the CLI would get an unusable handle while we kept the pipe end open.
            if (fail == "std_inherit" || !SetHandleInformation(h, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT))
            {
                foreach (IntPtr sh in std) CloseHandle(sh);
                CloseHandle(h);
                return EXIT_SPAWN;
            }
            std.Add(h);
        }
        IntPtr size = IntPtr.Zero;
        InitializeProcThreadAttributeList(IntPtr.Zero, 1, 0, ref size);
        IntPtr attrs = Marshal.AllocHGlobal(size);
        IntPtr list = Marshal.AllocHGlobal(IntPtr.Size * Math.Max(std.Count, 1));
        for (int i = 0; i < std.Count; i++) Marshal.WriteIntPtr(list, i * IntPtr.Size, std[i]);
        uint flags = 0;
        if (std.Count > 0)
        {
            if (!InitializeProcThreadAttributeList(attrs, 1, 0, ref size)
                || !UpdateProcThreadAttribute(attrs, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST, list,
                    (IntPtr)(IntPtr.Size * std.Count), IntPtr.Zero, IntPtr.Zero))
            {
                foreach (IntPtr sh in std) CloseHandle(sh);
                return EXIT_SPAWN;
            }
            si.lpAttributeList = attrs;
            flags = EXTENDED_STARTUPINFO_PRESENT;
        }
        string extra = Env("M9H_TARGET_ARGS") ?? "";
        string tail = TailOfCommandLine();
        var cmd = new StringBuilder(Quote(target));
        if (extra.Length > 0) cmd.Append(' ').Append(extra);
        if (tail.Length > 0) cmd.Append(' ').Append(tail);
        PROCESS_INFORMATION pi;
        long tSpawn = Stopwatch.GetTimestamp();
        bool ok = CreateProcess(null, cmd, IntPtr.Zero, IntPtr.Zero, std.Count > 0, flags, IntPtr.Zero, null, ref si, out pi);
        if (std.Count > 0) DeleteProcThreadAttributeList(attrs);
        Marshal.FreeHGlobal(attrs);
        Marshal.FreeHGlobal(list);
        // 4. never hold a pipe end open: our std handles are closed whether or not the spawn worked
        foreach (IntPtr h in std) CloseHandle(h);
        // The job handle is deliberately NOT closed on this path: once this process is in the job,
        // closing the last job handle makes KILL_ON_JOB_CLOSE terminate this process with code 0
        // before it can return its own code (observed on 2026-12-15, Windows 11, E0 spawn_fail).
        // Process exit releases it after the exit code is set.
        if (!ok) return EXIT_SPAWN;
        CloseHandle(pi.hThread);

        // 5. the record; pi.hProcess and job stay open until this process exits
        long deadline;
        try
        {
            WriteByRename(dir, "record-" + nonce + ".json",
                "{\"nonce\":\"" + nonce + "\",\"launcher_pid\":" + Process.GetCurrentProcess().Id
                + ",\"cli_pid\":" + pi.dwProcessId + ",\"cli_handle\":" + pi.hProcess.ToInt64()
                + ",\"job_handle\":" + job.ToInt64() + ",\"t_job\":" + tJob + ",\"t_spawn\":" + tSpawn
                + ",\"qpc_freq\":" + Stopwatch.Frequency + "}");
            deadline = Stopwatch.GetTimestamp() + timeoutMs * Stopwatch.Frequency / 1000;
        }
        catch (Exception) { return Expire(job, EXIT_RECORD); }

        // 6. the watchdog
        string ackPath = Path.Combine(dir, "ack-" + nonce);
        long t;
        Outcome o = Watch(delegate { return File.Exists(ackPath); }, Stopwatch.GetTimestamp, deadline,
            delegate { Thread.Sleep(5); }, out t);
        if (o == Outcome.Expire) return Expire(job, EXIT_EXPIRED);
        try { WriteByRename(dir, "accepted-" + nonce + ".json", "{\"nonce\":\"" + nonce + "\",\"t\":" + t + "}"); }
        catch (Exception) { return Expire(job, EXIT_RECORD); }

        // 7. wait for the CLI; exit with its code
        WaitForSingleObject(pi.hProcess, INFINITE);
        uint code;
        if (!GetExitCodeProcess(pi.hProcess, out code)) code = 1;
        return unchecked((int)code);
    }

    // Terminate the whole job (this process included) with the given code. If that call fails, or
    // the failure is injected, return EXIT_TERMINATE_FAILED: exiting releases this process's job
    // handle, and KILL_ON_JOB_CLOSE stops the job once no other process holds one.
    static int Expire(IntPtr job, int code)
    {
        if (Env("M9H_TEST_FAIL_TERMINATE") != "1" && TerminateJobObject(job, (uint)code))
        {
            Thread.Sleep(INFINITE_SLEEP_MS); // not reached once the job is terminated
        }
        return EXIT_TERMINATE_FAILED;
    }

    const int INFINITE_SLEEP_MS = 60000;
}
