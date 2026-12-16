using System.Collections.Generic;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;

namespace Foreman.Tools.Editor
{
    /// <summary>
    /// Lightmap bake for the zone recipe:
    ///   -executeMethod Foreman.Tools.Editor.Bake.Lightmaps -foremanScene Assets/Game/Scenes/AshenMarsh.unity
    /// The card must list the scene (and its lighting data) in exclusive + allow_binary.
    /// </summary>
    public static class Bake
    {
        public static void Lightmaps()
        {
            var scene = ForemanOutput.Arg("-foremanScene");
            if (string.IsNullOrEmpty(scene))
            {
                Debug.LogError("Foreman: -foremanScene is required");
                EditorApplication.Exit(1);
                return;
            }
            EditorSceneManager.OpenScene(scene, OpenSceneMode.Single);
            var started = EditorApplication.timeSinceStartup;
            var ok = Lightmapping.Bake();
            if (ok) EditorSceneManager.SaveOpenScenes();
            ForemanOutput.WriteMetrics("metrics.bake.json", new Dictionary<string, double>
            {
                { "bake_ok", ok ? 1 : 0 },
                { "bake_seconds", EditorApplication.timeSinceStartup - started },
            });
            EditorApplication.Exit(ok ? 0 : 1);
        }
    }
}
