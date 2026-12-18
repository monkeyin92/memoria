package mediaedge

import (
	"encoding/base64"
	"testing"
	"time"
)

func BenchmarkAudioFrameHotPath(b *testing.B) {
	pcm := make([]byte, 640)
	for i := range pcm {
		pcm[i] = byte(i)
	}

	b.Run("LegacyB64EncodeDoubleDecode", func(b *testing.B) {
		b.ReportAllocs()
		for i := 0; i < b.N; i++ {
			frame := AudioFrame{
				SessionID:          "bench-s",
				StreamEpoch:        1,
				Sequence:           uint64(i),
				CaptureStartSample: uint64(i) * 320,
				FrameSamples:       320,
				PayloadB64:         base64.StdEncoding.EncodeToString(pcm),
			}
			if err := frame.Validate("bench-s", 1); err != nil {
				b.Fatal(err)
			}
			if _, err := frame.Payload(); err != nil {
				b.Fatal(err)
			}
		}
	})

	b.Run("FastPayloadBytesZeroCopy", func(b *testing.B) {
		b.ReportAllocs()
		for i := 0; i < b.N; i++ {
			frame := AudioFrame{
				SessionID:          "bench-s",
				StreamEpoch:        1,
				Sequence:           uint64(i),
				CaptureStartSample: uint64(i) * 320,
				FrameSamples:       320,
				PayloadBytes:       pcm,
			}
			if err := frame.Validate("bench-s", 1); err != nil {
				b.Fatal(err)
			}
			if _, err := frame.Payload(); err != nil {
				b.Fatal(err)
			}
		}
	})

	b.Run("PriorityLaneStatsAndChurn", func(b *testing.B) {
		b.ReportAllocs()
		now := time.Now()
		lane, err := newDevicePriorityLane(DefaultDeviceBackpressureConfig())
		if err != nil {
			b.Fatal(err)
		}
		lane.now = func() time.Time { return now }
		for i := 0; i < 10; i++ {
			lane.enqueue(deviceLaneItem{priority: 2, kind: "audio", payload: pcm, enqueuedAt: now})
		}
		b.ResetTimer()
		for i := 0; i < b.N; i++ {
			_, _ = lane.stats()
			if item, ok := lane.tryPop(); ok {
				lane.enqueue(item)
			}
		}
	})
}
