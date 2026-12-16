using System.Collections.Generic;
using System.IO;
using System.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;

namespace Foreman.Tools.Editor
{
    /// <summary>
    /// Preview screenshots from scene cameras (needs a GPU: do not pass -nographics):
    ///   -executeMethod Foreman.Tools.Editor.Capture.Screenshots -foremanScene Assets/Scenes/X.unity
    ///   [-foremanCameras PreviewCam,Overview] [-foremanWidth 1280 -foremanHeight 720]
    /// Writes shot_*.png into the Foreman output folder, where Foreman picks them up as artifacts.
    /// </summary>
    public static class Capture
    {
        public static void Screenshots()
        {
            var scene = ForemanOutput.Arg("-foremanScene");
            if (!string.IsNullOrEmpty(scene)) EditorSceneManager.OpenScene(scene, OpenSceneMode.Single);
            var width = int.Parse(ForemanOutput.Arg("-foremanWidth", "1280"));
            var height = int.Parse(ForemanOutput.Arg("-foremanHeight", "720"));
            var wanted = ForemanOutput.Arg("-foremanCameras", "")
                .Split(',').Select(s => s.Trim()).Where(s => s.Length > 0).ToList();
            var cameras = Object.FindObjectsOfType<Camera>(true)
                .Where(c => wanted.Count == 0 || wanted.Contains(c.name)).ToList();
            var count = 0;
            foreach (var cam in cameras)
            {
                var rt = new RenderTexture(width, height, 24);
                var previous = cam.targetTexture;
                cam.targetTexture = rt;
                cam.Render();
                RenderTexture.active = rt;
                var tex = new Texture2D(width, height, TextureFormat.RGB24, false);
                tex.ReadPixels(new Rect(0, 0, width, height), 0, 0);
                tex.Apply();
                var file = Path.Combine(ForemanOutput.Directory(), "shot_" + Safe(cam.name) + ".png");
                File.WriteAllBytes(file, tex.EncodeToPNG());
                cam.targetTexture = previous;
                RenderTexture.active = null;
                Object.DestroyImmediate(tex);
                Object.DestroyImmediate(rt);
                count++;
            }
            ForemanOutput.WriteMetrics("metrics.capture.json", new Dictionary<string, double> { { "screenshots", count } });
            EditorApplication.Exit(count > 0 ? 0 : 1);
        }

        private static string Safe(string name)
        {
            return new string(name.Select(ch => char.IsLetterOrDigit(ch) ? ch : '_').ToArray());
        }
    }
}
