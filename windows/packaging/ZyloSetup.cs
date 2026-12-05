using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Net;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("liNi Desktop Assistant Setup")]
[assembly: AssemblyProduct("liNi Desktop Assistant")]
[assembly: AssemblyVersion("6.5.4.0")]
[assembly: AssemblyFileVersion("6.5.4.0")]

internal sealed class ZyloSetup : Form
{
    private const string AppUserModelId = "ZYLO.DesktopAssistant";
    private const int FirstSupportedPythonMinor = 11;
    private const int LastSupportedPythonMinor = 15;
    private const string PythonSite = "https://www.python.org";
    private readonly Button install = new Button { Text = "Install", Width = 100, Height = 32 };
    private readonly CheckBox launch = new CheckBox { Text = "Open liNi after installation", Checked = true, AutoSize = true };
    private readonly TextBox output = new TextBox { Multiline = true, ReadOnly = true, ScrollBars = ScrollBars.Vertical, Dock = DockStyle.Fill };
    private readonly Label status = new Label { Text = "Ready to install", AutoSize = true };
    private readonly BackgroundWorker worker = new BackgroundWorker { WorkerReportsProgress = true };

    [STAThread]
    private static void Main(string[] args)
    {
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        if (String.Equals(Path.GetFileName(Application.ExecutablePath), "ZYLO.exe", StringComparison.OrdinalIgnoreCase))
        {
            try {
                var start = PythonLaunchInfo(AppDomain.CurrentDomain.BaseDirectory);
                if (Array.IndexOf(args, "--chats") >= 0) start.Arguments += " --chats";
                Process.Start(start);
            }
            catch (Exception ex) { MessageBox.Show("Could not open liNi. " + ex.Message, "liNi Desktop Assistant", MessageBoxButtons.OK, MessageBoxIcon.Error); }
            return;
        }
        Application.Run(new ZyloSetup());
    }

    private ZyloSetup()
    {
        Text = "liNi 6.5.4 Setup";
        Icon = System.Drawing.Icon.ExtractAssociatedIcon(Application.ExecutablePath);
        StartPosition = FormStartPosition.CenterScreen;
        MinimumSize = new Size(520, 390);
        ClientSize = new Size(600, 380);
        Font = new Font("Segoe UI", 10);
        var layout = new TableLayoutPanel { ColumnCount = 1, RowCount = 5, Dock = DockStyle.Fill, Padding = new Padding(20) };
        layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
        layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
        layout.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
        layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
        layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
        layout.Controls.Add(new Label { Text = "Install liNi 6.5.4 · Voice and Chats", AutoSize = true, Font = new Font("Segoe UI", 17, FontStyle.Bold) }, 0, 0);
        layout.Controls.Add(new Label {
            Text = "Adds liNi Chats to Windows Search and Voice to Settings.",
            AutoSize = true, MaximumSize = new Size(510, 0), Margin = new Padding(3, 8, 3, 12)
        }, 0, 1);
        layout.Controls.Add(output, 0, 2);
        status.Margin = new Padding(3, 8, 3, 4);
        layout.Controls.Add(status, 0, 3);
        var actions = new FlowLayoutPanel { Dock = DockStyle.Fill, AutoSize = true, FlowDirection = FlowDirection.RightToLeft, WrapContents = false };
        actions.Controls.Add(install);
        launch.Margin = new Padding(3, 9, 12, 3);
        actions.Controls.Add(launch);
        layout.Controls.Add(actions, 0, 4);
        Controls.Add(layout);
        AcceptButton = install;
        install.Click += delegate {
            if (install.Text == "Close") { Close(); return; }
            output.Clear();
            status.Text = "Installing...";
            install.Enabled = false;
            launch.Enabled = false;
            worker.RunWorkerAsync();
        };
        FormClosing += delegate(object sender, FormClosingEventArgs e) { e.Cancel = worker.IsBusy; };
        worker.DoWork += delegate(object sender, DoWorkEventArgs e) {
            e.Result = InstallApp(message => worker.ReportProgress(0, message));
        };
        worker.ProgressChanged += delegate(object sender, ProgressChangedEventArgs e) {
            output.AppendText((string)e.UserState + Environment.NewLine);
        };
        worker.RunWorkerCompleted += Finished;
    }

    private void Finished(object sender, RunWorkerCompletedEventArgs e)
    {
        install.Enabled = true;
        if (e.Error != null)
        {
            status.Text = "Installation stopped. You can retry.";
            output.AppendText(Environment.NewLine + e.Error.Message + Environment.NewLine);
            launch.Enabled = true;
            install.Text = "Retry";
            return;
        }
        string appPath = (string)e.Result;
        try
        {
            CreateShortcut(appPath, Environment.GetFolderPath(Environment.SpecialFolder.Programs));
            CreateShortcut(appPath, Environment.GetFolderPath(Environment.SpecialFolder.Programs), true);
            status.Text = "liNi 6.5.4 installed. Search Windows for liNi Chats.";
        }
        catch (Exception ex)
        {
            status.Text = "Installed. Windows could not create the Start menu shortcut.";
            output.AppendText(ex.Message + Environment.NewLine + "Installation folder: " + appPath + Environment.NewLine);
        }
        install.Text = "Close";
        if (launch.Checked)
        {
            try { Process.Start(LaunchInfo(appPath)); }
            catch (Exception ex) {
                output.AppendText("Windows could not open liNi: " + ex.Message + Environment.NewLine);
            }
        }
    }

    private static string InstallApp(Action<string> log)
    {
        using (var setupLock = new Mutex(false, @"Local\ZYLODesktopAssistantSetup"))
        {
            bool ownsLock;
            try { ownsLock = setupLock.WaitOne(0); }
            catch (AbandonedMutexException) { ownsLock = true; }
            if (!ownsLock) throw new InvalidOperationException("Another liNi installer is running.");
            try
            {
                Mutex activeApp;
                if (Mutex.TryOpenExisting(@"Local\ZYLODesktopAssistantWin11", System.Security.AccessControl.MutexRights.Synchronize, out activeApp))
                {
                    activeApp.Dispose();
                    throw new InvalidOperationException("Quit liNi from its notification area icon and click Retry.");
                }
                log("Checking for 64-bit Python...");
                string python = FindPython() ?? InstallPython(log);
                log("Using " + python);
                string basePath = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs", "ZYLO");
                string appPath = UnpackRelease(basePath);
                string runtime = FindInstalledRuntime(appPath, basePath);
                if (runtime == null)
                {
                    string envPath = Path.Combine(appPath, ".venv");
                    runtime = Path.Combine(envPath, "Scripts", "python.exe");
                    if (!File.Exists(runtime) || Run(runtime, "-I -m pip --version", appPath, null) != 0)
                        RunChecked(python, "-I -m venv " + Quote(envPath), appPath, log, "Could not create the Python environment.");
                    InstallDependencies(runtime, appPath, log);
                    RunChecked(runtime, ImportCheck, appPath, log, "liNi could not load its application modules.");
                }
                else
                {
                    log("Reusing the installed liNi dependencies.");
                }
                InstallOptionalFeatures(runtime, appPath, log);
                string runtimeWindowed = Path.Combine(Path.GetDirectoryName(runtime), "pythonw.exe");
                File.WriteAllText(Path.Combine(appPath, "python-runtime.txt"), runtimeWindowed);
                File.Copy(Application.ExecutablePath, Path.Combine(appPath, "ZYLO.exe"), true);
                try { UpdateStartup(appPath); }
                catch (UnauthorizedAccessException) { log("Windows blocked the sign-in shortcut update."); }
                catch (System.Security.SecurityException) { log("Windows blocked the sign-in shortcut update."); }
                PrepareProfile(runtime, appPath, log);
                return appPath;
            }
            finally { setupLock.ReleaseMutex(); }
        }
    }

    private static void UpdateStartup(string appPath)
    {
        using (var key = Microsoft.Win32.Registry.CurrentUser.OpenSubKey(
            @"Software\Microsoft\Windows\CurrentVersion\Run", true))
        {
            const string name = "ZYLODesktopAssistant";
            if (key != null && key.GetValue(name) is string)
                key.SetValue(name, Quote(LaunchInfo(appPath).FileName) + " --background");
        }
    }

    private static readonly string ImportCheck = "-E -s -c " + Quote("import zylo_win11, setup_app, pdfplumber");

    private static void PrepareProfile(string runtime, string appPath, Action<string> log)
    {
        string command = "from step_desklet.core.config import refresh_local_date; " +
            "from step_desklet.core.skills import ensure_skills_directory; " +
            "from step_desklet.win11.voice_models import models_root, remove_retired_models; " +
            "ensure_skills_directory(); refresh_local_date(); remove_retired_models(models_root())";
        if (Run(runtime, "-E -s -B -c " + Quote(command), appPath, log) != 0)
            log("liNi will refresh the bundled skills and local date when it starts.");
    }

    private static string FindInstalledRuntime(string appPath, string basePath)
    {
        string requirements = File.ReadAllText(Path.Combine(appPath, "requirements.txt"));
        string constraints = File.ReadAllText(Path.Combine(appPath, "requirements-lock.txt"));
        foreach (string release in Directory.GetDirectories(basePath, "app-*"))
        {
            string scripts = Path.Combine(release, ".venv", "Scripts");
            string runtime = Path.Combine(scripts, "python.exe");
            string otherRequirements = Path.Combine(release, "requirements.txt");
            string otherConstraints = Path.Combine(release, "requirements-lock.txt");
            if (!File.Exists(runtime) || !File.Exists(Path.Combine(scripts, "pythonw.exe")) ||
                !File.Exists(otherRequirements) || !File.Exists(otherConstraints) ||
                File.ReadAllText(otherRequirements) != requirements || File.ReadAllText(otherConstraints) != constraints)
                continue;
            try
            {
                if (Run(runtime, "-I -m pip check", appPath, null) == 0 && Run(runtime, ImportCheck, appPath, null) == 0)
                    return runtime;
            }
            catch (Win32Exception) { }
        }
        return null;
    }

    private static void InstallDependencies(string runtime, string appPath, Action<string> log)
    {
        log("Installing liNi's Python dependencies...");
        RunChecked(runtime, "-I -m pip install --disable-pip-version-check --no-input --retries 2 --timeout 15 -r requirements.txt -c requirements-lock.txt",
            appPath, log, "Dependency installation failed. Check the error above and click Retry.");
        RunChecked(runtime, "-I -m pip check", appPath, log, "The installed dependencies failed their compatibility check.");
    }

    private static void InstallOptionalFeatures(string runtime, string appPath, Action<string> log)
    {
        InstallOptionalPackage(runtime, appPath, log, "voice transcription",
            "transcribe-cpp==0.4.2 transcribe-cpp-native==0.4.2");
        InstallOptionalPackage(runtime, appPath, log, "advanced chat formatting",
            "PyQt6-WebEngine==6.140.1 Pygments==2.20.0");
        InstallOptionalPackage(runtime, appPath, log, "GPU-accelerated OCR",
            "rapidocr==3.10.0 onnxruntime-directml==1.24.4");
    }

    private static void InstallOptionalPackage(string runtime, string appPath, Action<string> log,
                                               string feature, string packages)
    {
        log("Checking support for " + feature + "...");
        try
        {
            if (Run(runtime, "-I -m pip install --only-binary=:all: --disable-pip-version-check --no-input --retries 1 --timeout 10 -c requirements-lock.txt " + packages,
                    appPath, log) == 0)
                return;
        }
        catch (Win32Exception ex)
        {
            log(ex.Message);
        }
        log("liNi can start, but " + feature + " could not be installed. Run this installer again to retry.");
    }

    private static string UnpackRelease(string basePath)
    {
        using (Stream payload = Assembly.GetExecutingAssembly().GetManifestResourceStream("ZyloPayload.zip"))
        using (var sha = SHA256.Create())
        {
            string releaseId = BitConverter.ToString(sha.ComputeHash(payload)).Replace("-", "").Substring(0, 16).ToLowerInvariant();
            string root = Path.GetFullPath(Path.Combine(basePath, "app-" + releaseId));
            string prefix = root + Path.DirectorySeparatorChar;
            Directory.CreateDirectory(root);
            payload.Position = 0;
            using (var archive = new ZipArchive(payload, ZipArchiveMode.Read))
            {
                foreach (ZipArchiveEntry entry in archive.Entries)
                {
                    string target = Path.GetFullPath(Path.Combine(root, entry.FullName));
                    if (!target.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
                        throw new InvalidDataException("An embedded file would extract outside the installation folder.");
                    Directory.CreateDirectory(Path.GetDirectoryName(target));
                    using (Stream input = entry.Open())
                    using (var destination = File.Create(target))
                        input.CopyTo(destination);
                }
            }
            return root;
        }
    }

    private static string FindPython()
    {
        var candidates = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var folders = new List<string>((Environment.GetEnvironmentVariable("PATH") ?? "").Split(';'));
        AddRegisteredPythonFolders(folders, Registry.CurrentUser);
        AddRegisteredPythonFolders(folders, Registry.LocalMachine);
        var common = new[] {
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs", "Python"),
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), "AppData", "Local", "Programs", "Python"),
            Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles)
        };
        foreach (string parent in common)
        {
            if (!Directory.Exists(parent)) continue;
            try { folders.AddRange(Directory.GetDirectories(parent, "Python3*")); }
            catch (UnauthorizedAccessException) { }
        }
        foreach (string path in folders)
        {
            string folder = path.Trim().Trim('"');
            if (!Path.IsPathRooted(folder) || folder.IndexOf("WindowsApps", StringComparison.OrdinalIgnoreCase) >= 0)
                continue;
            string candidate = Path.Combine(folder, "python.exe");
            if (candidates.Add(candidate) && IsCompatiblePython(candidate)) return candidate;
        }
        return null;
    }

    private static void AddRegisteredPythonFolders(List<string> folders, RegistryKey hive)
    {
        try
        {
            using (var core = hive.OpenSubKey(@"Software\Python\PythonCore"))
            {
                if (core == null) return;
                foreach (string tag in core.GetSubKeyNames())
                {
                    using (var installPath = core.OpenSubKey(tag + @"\InstallPath"))
                    {
                        string folder = installPath == null ? null : installPath.GetValue("") as string;
                        if (!String.IsNullOrWhiteSpace(folder)) folders.Add(folder);
                    }
                }
            }
        }
        catch (System.Security.SecurityException) { }
        catch (UnauthorizedAccessException) { }
    }

    private static bool IsCompatiblePython(string executable)
    {
        if (!File.Exists(executable) || !File.Exists(Path.Combine(Path.GetDirectoryName(executable), "pythonw.exe")))
            return false;
        string probe = "import ensurepip, sys, sysconfig, venv; sys.exit(not (" +
            "sys.implementation.name == 'cpython' and sys.version_info.major == 3 and " +
            FirstSupportedPythonMinor + " <= sys.version_info.minor <= " + LastSupportedPythonMinor +
            " and sys.version_info.releaselevel == 'final' and sysconfig.get_platform() == 'win-amd64'" +
            " and not sysconfig.get_config_var('Py_GIL_DISABLED')))";
        try
        {
            return Run(executable, "-I -c " + Quote(probe), Environment.SystemDirectory, null) == 0;
        }
        catch (Win32Exception) { return false; }
    }

    private static Version SelectPythonRelease(string index)
    {
        Version latest = null;
        foreach (Match match in Regex.Matches(index,
            @"href\s*=\s*[""'](?:https://www\.python\.org)?/ftp/python/(3\.\d{1,2}\.\d{1,3})/python-\1-amd64\.exe[""']"))
        {
            var version = new Version(match.Groups[1].Value);
            if (version.Minor >= FirstSupportedPythonMinor && version.Minor <= LastSupportedPythonMinor &&
                (latest == null || version > latest))
                latest = version;
        }
        return latest;
    }

    private static HttpWebResponse OpenPythonDownload(string path)
    {
        var request = (HttpWebRequest)WebRequest.Create(PythonSite + path);
        request.AllowAutoRedirect = false;
        request.Timeout = 30000;
        request.ReadWriteTimeout = 30000;
        var response = (HttpWebResponse)request.GetResponse();
        if (response.StatusCode == HttpStatusCode.OK) return response;
        response.Dispose();
        throw new InvalidOperationException("python.org did not return the requested file.");
    }

    private static void VerifyPythonInstaller(string path)
    {
        string verify = "$sig = Get-AuthenticodeSignature -LiteralPath '" + path.Replace("'", "''") + "'\n" +
            "if ($sig.Status -eq 'Valid' -and $sig.SignerCertificate.GetNameInfo('SimpleName', $false) " +
            "-ceq 'Python Software Foundation') { exit 0 }; exit 1";
        string powershell = Path.Combine(Environment.SystemDirectory, @"WindowsPowerShell\v1.0\powershell.exe");
        string args = "-NoLogo -NoProfile -NonInteractive -EncodedCommand " +
            Convert.ToBase64String(Encoding.Unicode.GetBytes(verify));
        RunChecked(powershell, args, Environment.SystemDirectory, null,
            "The download could not be verified as a Python Software Foundation installer.");
    }

    private static string InstallPython(Action<string> log)
    {
        string folder = Path.Combine(Path.GetTempPath(), "lini-python-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(folder);
        string installer = Path.Combine(folder, "python-setup.exe");
        try
        {
            log("No compatible Python found. Checking python.org for the latest supported release...");
            ServicePointManager.SecurityProtocol = SecurityProtocolType.Tls12;
            Version version;
            using (var response = OpenPythonDownload("/downloads/windows/"))
            using (var reader = new StreamReader(response.GetResponseStream()))
                version = SelectPythonRelease(reader.ReadToEnd());
            if (version == null)
                throw new InvalidOperationException("No compatible 64-bit Python installer was listed on python.org.");

            log("Downloading Python " + version + " (64-bit)...");
            using (var response = OpenPythonDownload("/ftp/python/" + version + "/python-" + version + "-amd64.exe"))
            using (var source = response.GetResponseStream())
            using (var destination = File.Open(installer, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                source.CopyTo(destination);

            VerifyPythonInstaller(installer);
            log("Installing Python " + version + " for this Windows account...");
            int result = Run(installer, "/quiet /norestart InstallAllUsers=0 Include_launcher=0 " +
                "Include_pip=1 Include_test=0 Include_doc=0 Shortcuts=0 PrependPath=0", folder, log);
            if (result != 0 && result != 3010)
                throw new InvalidOperationException("Python Setup exited with code " + result + ". Click Retry to try again.");

            string python = FindPython();
            if (python != null) return python;
            if (result == 3010)
                throw new InvalidOperationException("Restart Windows to finish installing Python, then run liNi Setup again.");
            throw new InvalidOperationException("Python Setup finished, but liNi could not find a compatible Python installation.");
        }
        catch (WebException error)
        {
            throw new InvalidOperationException("Could not download Python from python.org. Check your connection and click Retry. " +
                error.Message, error);
        }
        finally
        {
            try
            {
                File.Delete(installer);
                Directory.Delete(folder);
            }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
        }
    }

    private static ProcessStartInfo LaunchInfo(string appPath)
    {
        return new ProcessStartInfo(Path.Combine(appPath, "ZYLO.exe")) {
            WorkingDirectory = appPath, UseShellExecute = false
        };
    }

    private static ProcessStartInfo PythonLaunchInfo(string appPath)
    {
        string runtime = File.ReadAllText(Path.Combine(appPath, "python-runtime.txt")).Trim();
        return new ProcessStartInfo(runtime, Quote(Path.Combine(appPath, "zylo_win11.py"))) {
            WorkingDirectory = appPath, UseShellExecute = false
        };
    }

    private static void CreateShortcut(string appPath, string programs, bool chats = false)
    {
        Directory.CreateDirectory(programs);
        var start = LaunchInfo(appPath);
        dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell", true));
        string label = chats ? "Chats" : "Desktop Assistant";
        string basePath = Path.GetDirectoryName(appPath);
        foreach (string brand in new[] { "liNi", "ZYLO" })
        {
            string shortcutPath = Path.Combine(programs, brand + " " + label + ".lnk");
            bool legacy = brand == "ZYLO";
            if (legacy && !File.Exists(shortcutPath)) continue;
            dynamic shortcut = shell.CreateShortcut(shortcutPath);
            if (legacy && !IsManagedLauncher((string)shortcut.TargetPath, basePath)) continue;
            shortcut.TargetPath = start.FileName;
            shortcut.Arguments = chats ? " --chats" : "";
            shortcut.WorkingDirectory = start.WorkingDirectory;
            shortcut.Description = "Open liNi " + label;
            shortcut.IconLocation = start.FileName + ",0";
            shortcut.Save();
            SetShortcutAppId(shortcutPath, chats ? AppUserModelId + ".Chats" : AppUserModelId);
        }
    }

    private static bool IsManagedLauncher(string target, string basePath)
    {
        if (String.IsNullOrEmpty(target) || !Path.IsPathRooted(target) ||
            !String.Equals(Path.GetFileName(target), "ZYLO.exe", StringComparison.OrdinalIgnoreCase))
            return false;
        string folder = Path.GetDirectoryName(Path.GetFullPath(target));
        return String.Equals(folder, basePath, StringComparison.OrdinalIgnoreCase) ||
            (Path.GetFileName(folder).StartsWith("app-", StringComparison.OrdinalIgnoreCase) &&
             String.Equals(Path.GetDirectoryName(folder), basePath, StringComparison.OrdinalIgnoreCase));
    }

    private static void SetShortcutAppId(string shortcutPath, string appId)
    {
        var shellLinkId = new Guid("00021401-0000-0000-C000-000000000046");
        object link = Activator.CreateInstance(Type.GetTypeFromCLSID(shellLinkId));
        var value = new PropVariant { Type = 31, Pointer = Marshal.StringToCoTaskMemUni(appId) };
        try
        {
            var file = (IPersistFile)link;
            const int ReadWrite = 2; // STGM_READWRITE
            file.Load(shortcutPath, ReadWrite);
            var store = (IPropertyStore)link;
            var key = new PropertyKey { FormatId = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"), Id = 5 };
            store.SetValue(ref key, ref value);
            store.Commit();
            file.Save(shortcutPath, true);
        }
        finally
        {
            Marshal.FreeCoTaskMem(value.Pointer);
            Marshal.FinalReleaseComObject(link);
        }
    }

    [StructLayout(LayoutKind.Sequential, Pack = 4)]
    private struct PropertyKey
    {
        public Guid FormatId;
        public uint Id;
    }

    // VT_LPWSTR uses the pointer at offset 8 in the x64 PROPVARIANT union.
    [StructLayout(LayoutKind.Explicit, Size = 24)]
    private struct PropVariant
    {
        [FieldOffset(0)] public ushort Type;
        [FieldOffset(8)] public IntPtr Pointer;
    }

    [ComImport, Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IPropertyStore
    {
        void GetCount(out uint count);
        void GetAt(uint index, out PropertyKey key);
        void GetValue(ref PropertyKey key, out PropVariant value);
        void SetValue(ref PropertyKey key, ref PropVariant value);
        void Commit();
    }

    private static void RunChecked(string executable, string args, string folder, Action<string> log, string error)
    {
        if (Run(executable, args, folder, log) != 0) throw new InvalidOperationException(error);
    }

    private static int Run(string executable, string args, string folder, Action<string> log)
    {
        using (var process = new Process())
        {
            process.StartInfo = new ProcessStartInfo(executable, args) {
                WorkingDirectory = folder, UseShellExecute = false, CreateNoWindow = true,
                RedirectStandardOutput = true, RedirectStandardError = true
            };
            process.OutputDataReceived += delegate(object sender, DataReceivedEventArgs e) { if (e.Data != null && log != null) log(e.Data); };
            process.ErrorDataReceived += delegate(object sender, DataReceivedEventArgs e) { if (e.Data != null && log != null) log(e.Data); };
            process.Start();
            process.BeginOutputReadLine();
            process.BeginErrorReadLine();
            process.WaitForExit();
            return process.ExitCode;
        }
    }

    private static string Quote(string value) { return "\"" + value + "\""; }
}
