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
            foreach (var label in new[] { "标准地块", "子地块" })
            {
                layout.Controls.Add(new Label { Text = label, AutoSize = true });
                var box = new ComboBox { Width = 290, DropDownStyle = ComboBoxStyle.DropDownList };
                layout.Controls.Add(box);
                boxes.Add(box);
            }
            var plot = boxes[0]; var sub = boxes[1];
            plot.SelectedIndexChanged += delegate {
                sub.Items.Clear();
                sub.Items.AddRange(tickets.Where(t => t.plot == (string)plot.SelectedItem)
                    .Select(t => t.sub_plot).Distinct().ToArray());
                if (sub.Items.Count > 0) sub.SelectedIndex = 0;
            };
            plot.Items.AddRange(tickets.Select(t => t.plot).Distinct().ToArray());
            plot.SelectedIndex = 0;
            var install = new Button { Text = "开始安装", AutoSize = true, DialogResult = DialogResult.OK };
            layout.Controls.Add(install, 1, 3);
            if (form.ShowDialog() != DialogResult.OK) return null;
            var selected = tickets.Single(t => t.plot == (string)plot.SelectedItem && t.sub_plot == (string)sub.SelectedItem);
            selected.code = serializer.Deserialize<Ticket>(Request("claim", serializer.Serialize(selected))).code;
            return selected;
        }
    }
    private static void Install()
    {
        foreach (ServiceController service in ServiceController.GetServices())
            using (service)
                if (service.ServiceName.StartsWith("AiInspection", StringComparison.OrdinalIgnoreCase))
                    throw new InvalidOperationException("本机已安装巡检服务，请通过管理后台更新。");

        Ticket ticket = SelectSite();
        if (ticket == null) return;
        string parent = Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles);
        string version = Assembly.GetExecutingAssembly().GetName().Version.ToString(3);
        string target = Path.Combine(parent, "ai_inspection_" + version);
        string setup = Path.Combine(target, @"deploy\install_hub_pilot.ps1");
        Console.WriteLine("俊巡客户端 " + version + "  安装目录：" + target);
        if (Directory.Exists(target))
            throw new IOException("目录已存在。如果上次已完成解压，可在管理员 PowerShell 中运行 " + setup + " 继续接入。");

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
            Directory.Move(stage, target);
        }
        finally
        {
            if (Directory.Exists(stage)) Directory.Delete(stage, true);
        }
        string shell = Path.Combine(Environment.SystemDirectory, @"WindowsPowerShell\v1.0\powershell.exe");
        var start = new ProcessStartInfo(shell, "-NoProfile -ExecutionPolicy Bypass -File \"" + setup + "\"");
        start.UseShellExecute = false;
        start.EnvironmentVariables["JUNFA_SETUP_CODE"] = ticket.code;
        start.EnvironmentVariables["JUNFA_SETUP_PLOT"] = ticket.plot;
        start.EnvironmentVariables["JUNFA_SETUP_SUB"] = ticket.sub_plot;
        start.WorkingDirectory = target;
        using (var process = Process.Start(start))
        {
            process.WaitForExit();
            if (process.ExitCode != 0)
                throw new InvalidOperationException("接入未完成。请核对上方提示，修正后在管理员 PowerShell 中运行 " + setup);
        }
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
