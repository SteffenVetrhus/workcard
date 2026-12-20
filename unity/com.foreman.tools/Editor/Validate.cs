using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text;
using System.Text.RegularExpressions;
using UnityEditor;
using UnityEngine;

namespace Foreman.Tools.Editor
{
    /// <summary>
    /// Asset budgets and hygiene, configured in .workcard/validation.json at the project root (before the rules moved
    /// there the file was .foreman/validation.json, which is still read when the new file is not there):
    ///
    ///   { "rules": [
    ///       { "path": "Assets/Game/Art/Textures", "max_texture_size": 2048 },
    ///       { "path": "Assets/Game/Art/Creatures", "max_triangles": 20000 },
    ///       { "path": "Assets/Game", "name_regex": "^[A-Z][A-Za-z0-9_]*$", "no_missing_scripts": true } ] }
    ///
    /// Batch mode: -executeMethod Foreman.Tools.Editor.Validate.Run  (writes validation.json and
    /// validation_errors; exits 1 on errors). In an EditMode test: Assert.IsEmpty(Validate.Collect()).
    /// </summary>
    public static class Validate
    {
        [Serializable]
        public class Rule
        {
            public string path = "Assets";
            public int max_texture_size;
            public int max_triangles;
            public string name_regex;
            public bool no_missing_scripts;
        }

        [Serializable]
        public class Rules
        {
            public Rule[] rules = new Rule[0];
        }

        public static void Run()
        {
            var problems = Collect();
            var json = new StringBuilder("{\"problems\":[");
            json.Append(string.Join(",", problems.Select(p => "\"" + p.Replace("\\", "/").Replace("\"", "'") + "\"")));
            json.Append("]}");
            File.WriteAllText(Path.Combine(ForemanOutput.Directory(), "validation.json"), json.ToString());
            ForemanOutput.WriteMetrics("metrics.validation.json",
                new Dictionary<string, double> { { "validation_errors", problems.Count } });
            foreach (var p in problems) Debug.LogWarning("Foreman validation: " + p);
            EditorApplication.Exit(problems.Count == 0 ? 0 : 1);
        }

        public static List<string> Collect(string configPath = null)
        {
            if (configPath == null)
                configPath = File.Exists(".workcard/validation.json") ? ".workcard/validation.json" : ".foreman/validation.json";
            var problems = new List<string>();
            if (!File.Exists(configPath)) return problems;
            var rules = JsonUtility.FromJson<Rules>(File.ReadAllText(configPath));
            foreach (var rule in rules.rules ?? new Rule[0])
            {
                var folder = new[] { rule.path };
                if (!AssetDatabase.IsValidFolder(rule.path)) continue;
                if (rule.max_texture_size > 0)
                    foreach (var path in Paths("t:Texture2D", folder))
                    {
                        var tex = AssetDatabase.LoadAssetAtPath<Texture2D>(path);
                        var importer = AssetImporter.GetAtPath(path) as TextureImporter;
                        if (tex != null && Math.Max(tex.width, tex.height) > rule.max_texture_size)
                            problems.Add(path + ": texture " + tex.width + "x" + tex.height + " exceeds " + rule.max_texture_size);
                        else if (importer != null && importer.maxTextureSize > rule.max_texture_size)
                            problems.Add(path + ": import max size " + importer.maxTextureSize + " exceeds " + rule.max_texture_size);
                    }
                if (rule.max_triangles > 0)
                    foreach (var path in Paths("t:Model", folder))
                    {
                        long triangles = 0;
                        foreach (var mesh in AssetDatabase.LoadAllAssetsAtPath(path).OfType<Mesh>())
                            for (var sub = 0; sub < mesh.subMeshCount; sub++)
                                triangles += (long)mesh.GetIndexCount(sub) / 3;
                        if (triangles > rule.max_triangles)
                            problems.Add(path + ": " + triangles + " triangles exceeds " + rule.max_triangles);
                    }
                if (!string.IsNullOrEmpty(rule.name_regex))
                {
                    var regex = new Regex(rule.name_regex);
                    foreach (var path in Paths("", folder).Where(p => !AssetDatabase.IsValidFolder(p)))
                    {
                        var name = Path.GetFileNameWithoutExtension(path);
                        if (!regex.IsMatch(name)) problems.Add(path + ": name does not match " + rule.name_regex);
                    }
                }
                if (rule.no_missing_scripts)
                    foreach (var path in Paths("t:Prefab", folder))
                    {
                        var root = AssetDatabase.LoadAssetAtPath<GameObject>(path);
                        if (root == null) continue;
                        foreach (var t in root.GetComponentsInChildren<Transform>(true))
                            if (GameObjectUtility.GetMonoBehavioursWithMissingScriptCount(t.gameObject) > 0)
                                problems.Add(path + ": missing script on " + t.name);
                    }
            }
            return problems;
        }

        private static IEnumerable<string> Paths(string filter, string[] folders)
        {
            return AssetDatabase.FindAssets(filter, folders).Select(AssetDatabase.GUIDToAssetPath).Distinct();
        }
    }
}
