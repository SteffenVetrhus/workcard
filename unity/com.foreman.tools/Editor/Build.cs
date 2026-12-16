using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using UnityEditor;
using UnityEditor.Build.Reporting;
using UnityEngine;

namespace Foreman.Tools.Editor
{
    /// <summary>
    /// Player build for the nightly-build recipe:
    ///   -executeMethod Foreman.Tools.Editor.Build.Player -foremanTarget StandaloneWindows64
    /// Writes build_size_mb, build_errors, build_warnings and build_seconds.
    /// </summary>
    public static class Build
    {
        public static void Player()
        {
            var targetName = ForemanOutput.Arg("-foremanTarget", EditorUserBuildSettings.activeBuildTarget.ToString());
            BuildTarget target;
            if (!Enum.TryParse(targetName, out target))
            {
                Debug.LogError("Foreman: unknown -foremanTarget " + targetName);
                EditorApplication.Exit(1);
                return;
            }
            var scenes = EditorBuildSettings.scenes.Where(s => s.enabled).Select(s => s.path).ToArray();
            var dir = Path.Combine(ForemanOutput.Directory(), "build", targetName);
            var report = BuildPipeline.BuildPlayer(new BuildPlayerOptions
            {
                scenes = scenes,
                locationPathName = Location(dir, target),
                target = target,
                options = BuildOptions.None,
            });
            var s = report.summary;
            ForemanOutput.WriteMetrics("metrics.build.json", new Dictionary<string, double>
            {
                { "build_size_mb", s.totalSize / (1024.0 * 1024.0) },
                { "build_errors", s.totalErrors },
                { "build_warnings", s.totalWarnings },
                { "build_seconds", s.totalTime.TotalSeconds },
            });
            EditorApplication.Exit(s.result == BuildResult.Succeeded ? 0 : 1);
        }

        private static string Location(string dir, BuildTarget target)
        {
            var name = string.IsNullOrEmpty(PlayerSettings.productName) ? "Game" : PlayerSettings.productName;
            if (target == BuildTarget.StandaloneWindows || target == BuildTarget.StandaloneWindows64)
                return Path.Combine(dir, name + ".exe");
            if (target == BuildTarget.StandaloneOSX)
                return Path.Combine(dir, name + ".app");
            if (target == BuildTarget.StandaloneLinux64)
                return Path.Combine(dir, name + ".x86_64");
            return dir;
        }
    }
}
