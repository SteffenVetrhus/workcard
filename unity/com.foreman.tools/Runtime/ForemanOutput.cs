using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Text;

namespace Foreman.Tools
{
    /// <summary>
    /// Where Foreman wants results (the -foremanOut command-line argument, set by the Unity runner),
    /// and how to write metrics it can gate on: a flat JSON object of numbers named metrics*.json.
    /// </summary>
    public static class ForemanOutput
    {
        public static string Arg(string name, string fallback = null)
        {
            var args = Environment.GetCommandLineArgs();
            for (var i = 0; i < args.Length - 1; i++)
                if (args[i] == name) return args[i + 1];
            return fallback;
        }

        public static string Directory()
        {
            var dir = Arg("-foremanOut", Path.Combine("Temp", "Foreman"));
            System.IO.Directory.CreateDirectory(dir);
            return dir;
        }

        public static void WriteMetrics(string fileName, IDictionary<string, double> values)
        {
            var sb = new StringBuilder("{");
            var first = true;
            foreach (var kv in values)
            {
                if (!first) sb.Append(',');
                first = false;
                sb.Append('"').Append(kv.Key).Append("\":").Append(kv.Value.ToString("R", CultureInfo.InvariantCulture));
            }
            sb.Append('}');
            File.WriteAllText(Path.Combine(Directory(), fileName), sb.ToString());
        }
    }
}
