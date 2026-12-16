using System;
using System.Collections;
using System.Collections.Generic;
using UnityEngine;
using UnityEngine.Profiling;

namespace Foreman.Tools
{
    /// <summary>
    /// Frame-time and memory capture for PlayMode playtests. Foreman gates on the metrics it writes
    /// (frame_ms_p50/p95/p99/max, memory_mb_peak). Typical use in a PlayMode test:
    ///
    ///   var perf = new PerfRecorder();
    ///   yield return perf.Record(30f);   // or call perf.Sample() each frame while a bot walks the route
    ///   perf.Write();
    /// </summary>
    public sealed class PerfRecorder
    {
        private readonly List<float> _frameMs = new List<float>(8192);
        private long _peakBytes;

        public int Frames => _frameMs.Count;

        public void Sample()
        {
            _frameMs.Add(Time.unscaledDeltaTime * 1000f);
            var bytes = Profiler.GetTotalAllocatedMemoryLong();
            if (bytes > _peakBytes) _peakBytes = bytes;
        }

        public IEnumerator Record(float seconds)
        {
            var end = Time.realtimeSinceStartup + seconds;
            while (Time.realtimeSinceStartup < end)
            {
                yield return null;
                Sample();
            }
        }

        public Dictionary<string, double> Summary()
        {
            var sorted = new List<float>(_frameMs);
            sorted.Sort();
            return new Dictionary<string, double>
            {
                { "frame_ms_p50", Percentile(sorted, 0.50) },
                { "frame_ms_p95", Percentile(sorted, 0.95) },
                { "frame_ms_p99", Percentile(sorted, 0.99) },
                { "frame_ms_max", sorted.Count > 0 ? sorted[sorted.Count - 1] : 0 },
                { "frames_sampled", sorted.Count },
                { "memory_mb_peak", _peakBytes / (1024.0 * 1024.0) },
            };
        }

        public void Write(string fileName = "metrics.perf.json")
        {
            ForemanOutput.WriteMetrics(fileName, Summary());
        }

        private static double Percentile(List<float> sorted, double p)
        {
            if (sorted.Count == 0) return 0;
            var index = (int)Math.Min(sorted.Count - 1, Math.Ceiling(p * sorted.Count) - 1);
            return sorted[Math.Max(0, index)];
        }
    }
}
