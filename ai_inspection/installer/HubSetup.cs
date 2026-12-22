using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Security.AccessControl;
using System.Security.Principal;
using System.ServiceProcess;
using System.Text;
using System.Linq;
using System.Windows.Forms;
using System.Collections.Generic;
using System.Web.Script.Serialization;

internal static class HubSetup
{
    public sealed class Ticket
    {
        public string plot { get; set; }
        public string sub_plot { get; set; }
        public string machine_id { get; set; }
        public string code { get; set; }
    }

    private static string Request(string method, string json)
    {
        System.Net.ServicePointManager.SecurityProtocol = System.Net.SecurityProtocolType.Tls12;
        var req = (System.Net.HttpWebRequest)System.Net.WebRequest.Create("https://chat.wy-jf.com:13121/ai_inspection/v1/installer/" + method);
        req.AllowAutoRedirect = false;
        req.Timeout = 20000;
        using (var key = new StreamReader(Assembly.GetExecutingAssembly().GetManifestResourceStream("install.key")))
            req.Headers["Authorization"] = "Bearer " + key.ReadToEnd().Trim();
        if (json != null)
        {
            req.Method = "POST";
            req.ContentType = "application/json";
            var bytes = Encoding.UTF8.GetBytes(json);
            using (var stream = req.GetRequestStream()) stream.Write(bytes, 0, bytes.Length);
        }
        try {
            using (var response = req.GetResponse())
            using (var reader = new StreamReader(response.GetResponseStream())) return reader.ReadToEnd();
        } catch (System.Net.WebException e) {
            if (e.Response == null) throw;
            using (var response = e.Response)
            using (var reader = new StreamReader(response.GetResponseStream()))
                throw new IOException("中台安装接口：" + reader.ReadToEnd());
        }
    }

    private static Ticket SelectSite()
    {
        var serializer = new JavaScriptSerializer();
        var tickets = serializer.Deserialize<Ticket[]>(Request("sites", null));
        if (tickets.Length == 0) throw new IOException("中台没有已启用的地块");
        using (var form = new Form { Text = "俊巡 · 新客户端安装", Width = 480, Height = 250,
                                     StartPosition = FormStartPosition.CenterScreen })
        {
            var layout = new TableLayoutPanel { Dock = DockStyle.Fill, Padding = new Padding(18), ColumnCount = 2 };
            form.Controls.Add(layout);
            var boxes = new List<ComboBox>();
            int siteRow = 1;
            foreach (var label in new[] { "标准地块", "子地块" })
            {
                layout.Controls.Add(new Label { Text = label, AutoSize = true }, 0, siteRow);
                var box = new ComboBox { Width = 290, DropDownStyle = ComboBoxStyle.DropDownList };
                layout.Controls.Add(box, 1, siteRow++);
                boxes.Add(box);
            }
            var plot = boxes[0]; var sub = boxes[1];
            var search = new TextBox { Width = 290 };
            layout.Controls.Add(new Label { Text = "搜索标准地块", AutoSize = true }, 0, 0);
            layout.Controls.Add(search, 1, 0);
            plot.SelectedIndexChanged += delegate {
                sub.Items.Clear();
                sub.Items.AddRange(tickets.Where(t => t.plot == (string)plot.SelectedItem)
                    .Select(t => t.sub_plot).Distinct().ToArray());
                if (sub.Items.Count > 0) sub.SelectedIndex = 0;
            };
            var plots = tickets.Select(t => t.plot).Distinct().ToArray();
            search.TextChanged += delegate {
                plot.Items.Clear();
                plot.Items.AddRange(plots.Where(name => name.IndexOf(search.Text.Trim(), StringComparison.OrdinalIgnoreCase) >= 0).ToArray());
                sub.Items.Clear();
                if (plot.Items.Count > 0)
                {
                    plot.SelectedIndex = 0;
                }
            };
            plot.Items.AddRange(plots);
            plot.SelectedIndex = 0;
            var install = new Button { Text = "开始安装", AutoSize = true };
            install.Click += delegate {
                if (plot.SelectedIndex < 0 || sub.SelectedIndex < 0)
                    MessageBox.Show("请先选择匹配的标准地块和子地块。");
                else form.DialogResult = DialogResult.OK;
            };
            layout.Controls.Add(install, 1, 3);
            if (form.ShowDialog() != DialogResult.OK) return null;
            return tickets.Single(t => t.plot == (string)plot.SelectedItem && t.sub_plot == (string)sub.SelectedItem);
        }
    }
    private static string PreferredParent()
    {
        var systemDrive = Path.GetPathRoot(Environment.SystemDirectory);
        var dataDrive = DriveInfo.GetDrives().Where(drive => drive.DriveType == DriveType.Fixed && drive.IsReady &&
            !String.Equals(drive.Name, systemDrive, StringComparison.OrdinalIgnoreCase) &&
            (drive.DriveFormat == "NTFS" || drive.DriveFormat == "ReFS"))
            .OrderBy(drive => String.Equals(drive.Name, @"D:\", StringComparison.OrdinalIgnoreCase) ? 0 : 1)
            .ThenBy(drive => drive.Name).FirstOrDefault();
        return dataDrive == null ? Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles) : dataDrive.RootDirectory.FullName;
    }

    private static bool ImportPrevious(string stage, string target, string version, Ticket ticket)
    {
        string previous = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), "ai_inspection_" + version);
        if (String.Equals(previous, target, StringComparison.OrdinalIgnoreCase) ||
            !File.Exists(Path.Combine(previous, "config.yaml")) ||
            !File.Exists(Path.Combine(previous, ".env")))
            return false;

        var start = new ProcessStartInfo(Path.Combine(stage, @"python\python.exe"), @"-X utf8 deploy\setup_hub_site.py");
        start.UseShellExecute = false;
        start.WorkingDirectory = stage;
        start.EnvironmentVariables["JUNFA_IMPORT_SOURCE"] = previous;
        start.EnvironmentVariables["JUNFA_IMPORT_TARGET"] = target;
        start.EnvironmentVariables["JUNFA_SETUP_PLOT"] = ticket.plot;
        start.EnvironmentVariables["JUNFA_SETUP_SUB"] = ticket.sub_plot;
        using (var process = Process.Start(start))
        {
            process.WaitForExit();
            if (process.ExitCode != 0)
                throw new IOException("旧安装配置未能导入。请核对所选地块及上方提示。");
        }
        Console.WriteLine("已找到本机旧安装的接入配置，将在新目录继续自检。");
        return true;
    }

    private static void Install()
    {
        foreach (ServiceController service in ServiceController.GetServices())
            using (service)
                if (service.ServiceName.StartsWith("AiInspection", StringComparison.OrdinalIgnoreCase))
                    throw new InvalidOperationException("本机已安装巡检服务，请通过管理后台更新。");

        Ticket ticket = SelectSite();
        if (ticket == null) return;
        string parent = PreferredParent();
        string version = Assembly.GetExecutingAssembly().GetName().Version.ToString(3);
        string target = Path.Combine(parent, "ai_inspection_" + version);
        string setup = Path.Combine(target, @"deploy\install_hub_pilot.ps1");
        Console.WriteLine("俊巡客户端 " + version + "  安装目录：" + target);
        var serializer = new JavaScriptSerializer();
        string checkpoint = Path.Combine(target, "setup-pending.json");
        if (Directory.Exists(target))
        {
            if (!File.Exists(checkpoint))
                throw new IOException("目标目录已存在，请确认是否为以前的安装目录：" + target);
            var previous = serializer.Deserialize<Ticket>(File.ReadAllText(checkpoint));
            if (previous.plot != ticket.plot || previous.sub_plot != ticket.sub_plot)
                throw new IOException("此电脑已有其他地块的待完成安装，请重新选择原地块。");
            ticket = previous;
            var setupFile = new FileInfo(setup);
            if ((setupFile.Exists && (setupFile.Attributes & FileAttributes.ReparsePoint) != 0) ||
                (File.GetAttributes(target) & FileAttributes.ReparsePoint) != 0 ||
                (File.GetAttributes(Path.GetDirectoryName(setup)) & FileAttributes.ReparsePoint) != 0)
                throw new IOException("待完成安装目录包含重定向，请核对安装目录。");
            using (var data = Assembly.GetExecutingAssembly().GetManifestResourceStream("client.zip"))
            using (var archive = new ZipArchive(data, ZipArchiveMode.Read))
                archive.GetEntry("deploy/install_hub_pilot.ps1").ExtractToFile(setup, true);
        }
        else
        {
            string stage = Path.Combine(parent, "JunfaSetup-" + Guid.NewGuid().ToString("N"));
            var acl = new DirectorySecurity();
            acl.SetAccessRuleProtection(true, false);
            foreach (var sid in new[] { WellKnownSidType.BuiltinAdministratorsSid, WellKnownSidType.LocalSystemSid })
                acl.AddAccessRule(new FileSystemAccessRule(new SecurityIdentifier(sid, null),
                    FileSystemRights.FullControl, InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit,
                    PropagationFlags.None, AccessControlType.Allow));
            Directory.CreateDirectory(stage, acl);
            try
            {
                Console.WriteLine("正在安装 Python 运行环境、取流组件和巡检程序…");
                using (var data = Assembly.GetExecutingAssembly().GetManifestResourceStream("client.zip"))
                using (var archive = new ZipArchive(data, ZipArchiveMode.Read))
                    archive.ExtractToDirectory(stage);
                if (!ImportPrevious(stage, target, version, ticket))
                    ticket.code = serializer.Deserialize<Ticket>(Request("claim", serializer.Serialize(ticket))).code;
                File.WriteAllText(Path.Combine(stage, "setup-pending.json"), serializer.Serialize(ticket));
                Directory.Move(stage, target);
            }
            finally
            {
                if (Directory.Exists(stage)) Directory.Delete(stage, true);
            }
        }
        string shell = Path.Combine(Environment.SystemDirectory, @"WindowsPowerShell\v1.0\powershell.exe");
        var start = new ProcessStartInfo(shell, "-NoProfile -ExecutionPolicy Bypass -File \"" + setup + "\"");
        start.UseShellExecute = false;
        start.EnvironmentVariables["JUNFA_FRESH_INSTALL"] = "1";
        start.EnvironmentVariables["JUNFA_SETUP_CODE"] = ticket.code ?? "";
        start.EnvironmentVariables["JUNFA_SETUP_PLOT"] = ticket.plot;
        start.EnvironmentVariables["JUNFA_SETUP_SUB"] = ticket.sub_plot;
        start.WorkingDirectory = target;
        using (var process = Process.Start(start))
        {
            process.WaitForExit();
            if (process.ExitCode != 0)
                throw new InvalidOperationException("安装已停止。请查看上方具体错误，然后重新打开本安装包并选同一地块。");
        }
        File.Delete(checkpoint);
        Console.WriteLine("巡检服务已启动。请在管理后台核对本地块的版本和最近心跳。");
    }

    [STAThread]
    public static int Main()
    {
        int result = 0;
        try { Install(); }
        catch (Exception ex) { Console.Error.WriteLine(ex.Message); result = 1; }
        Console.WriteLine("按回车键关闭。");
        Console.ReadLine();
        return result;
    }
}
