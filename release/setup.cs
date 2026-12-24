// SmartOverlay-Setup.exe: распаковывает во временную папку то же, что лежит в SmartOverlay-Setup.zip, и запускает
// installer.py. Нужен, чтобы человеку не приходилось распаковывать архив и искать в нём .cmd.
// Собирает release/build.py компилятором из .NET Framework: он есть в любой Windows 10 и 11. AnyCPU — чтобы на
// 32-битной Windows открылось понятное сообщение, а не «Это приложение не может быть запущено на вашем ПК».
using System;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Text;
using System.Threading;
using System.Windows.Forms;

[assembly: AssemblyTitle("Smart Overlay Setup")]
[assembly: AssemblyProduct("Smart Overlay")]

static class Setup
{
    static string Text(string ru, string uk, string en)
    {
        string language = CultureInfo.CurrentUICulture.TwoLetterISOLanguageName;
        return language == "ru" ? ru : language == "uk" ? uk : en;
    }

    static int Fail(string text)
    {
        if (Console.IsInputRedirected) Console.Error.WriteLine(text); // проверка без человека: окно ждало бы вечно
        else MessageBox.Show(text, "Smart Overlay", MessageBoxButtons.OK, MessageBoxIcon.Error);
        return 1;
    }

    static string Quote(string value)
    {
        int slashes = value.Length - value.TrimEnd('\\').Length;
        return "\"" + value.Replace("\"", "\\\"") + new string('\\', slashes) + "\"";
    }

    static void Unpack(string folder)
    {
        using (Stream data = Assembly.GetExecutingAssembly().GetManifestResourceStream("setup.zip"))
        using (ZipArchive archive = new ZipArchive(data, ZipArchiveMode.Read))
            foreach (ZipArchiveEntry entry in archive.Entries)
            {
                string path = Path.Combine(folder, entry.FullName.Replace('/', '\\'));
                Directory.CreateDirectory(Path.GetDirectoryName(path));
                using (Stream from = entry.Open())
                using (Stream to = File.Create(path)) from.CopyTo(to);
            }
    }

    static void Remove(string folder)
    {
        for (int attempt = 0; attempt < 10; attempt++) // антивирус может ещё держать файлы
        {
            try { Directory.Delete(folder, true); return; }
            catch (IOException) { Thread.Sleep(300); }
            catch (UnauthorizedAccessException) { Thread.Sleep(300); }
        }
    }

    [STAThread]
    static int Main(string[] args)
    {
        if (!Environment.Is64BitOperatingSystem)
            return Fail(Text(
                "Smart Overlay работает только на 64-битной Windows 10 или 11, а на этом компьютере Windows 32-битная.",
                "Smart Overlay працює лише на 64-бітній Windows 10 або 11, а на цьому комп'ютері Windows 32-бітна.",
                "Smart Overlay needs 64-bit Windows 10 or 11. This computer runs 32-bit Windows."));
        string folder = Path.Combine(Path.GetTempPath(), "SmartOverlaySetup-" + Guid.NewGuid().ToString("N"));
        try
        {
            try { Console.Title = "Smart Overlay"; } catch (IOException) { }
            Console.WriteLine("Smart Overlay…");
            Unpack(folder);
            StringBuilder line = new StringBuilder("-X utf8 " + Quote(Path.Combine(folder, "boot", "installer.py")));
            foreach (string arg in args) line.Append(' ').Append(Quote(arg));
            ProcessStartInfo start = new ProcessStartInfo(Path.Combine(folder, "boot", "python.exe"), line.ToString());
            start.UseShellExecute = false;
            int code;
            using (Process installer = Process.Start(start))
            {
                installer.WaitForExit();
                code = installer.ExitCode;
            }
            if (code != 0 && !Console.IsInputRedirected) // текст ошибки — выше, в этом же окне
            {
                Console.WriteLine();
                Console.WriteLine(Text("Нажмите любую клавишу, чтобы закрыть окно.",
                    "Натисніть будь-яку клавішу, щоб закрити вікно.", "Press any key to close."));
                Console.ReadKey(true);
            }
            return code;
        }
        catch (Exception e)
        {
            return Fail(Text("Установщик не запустился: ", "Установник не запустився: ", "Setup could not start: ")
                        + e.Message);
        }
        finally
        {
            if (Directory.Exists(folder)) Remove(folder);
        }
    }
}
