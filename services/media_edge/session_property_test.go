package mediaedge

import (
	"bytes"
	"context"
	"encoding/base64"
	"fmt"
	"math/rand"
	"testing"
)

func TestSessionGenerationAndPayloadProperties(t *testing.T) {
	rng := rand.New(rand.NewSource(20261122))

	// Property 1: AudioFrame.Payload() parity between PayloadBytes and PayloadB64
	for i := 0; i < 200; i++ {
		n := 2 + rng.Intn(1024)*2
		pcm := make([]byte, n)
		_, _ = rng.Read(pcm)
		b64Frame := AudioFrame{PayloadB64: base64.StdEncoding.EncodeToString(pcm)}
		rawFrame := AudioFrame{PayloadBytes: pcm}
		p1, err1 := b64Frame.Payload()
		p2, err2 := rawFrame.Payload()
		if err1 != nil || err2 != nil || !bytes.Equal(p1, p2) {
			t.Fatalf("payload parity violated at iter=%d: err1=%v err2=%v", i, err1, err2)
		}
	}

	// Property 2: Randomized GenerationFence state machine over 50 sessions × 40 steps
	for trial := 0; trial < 50; trial++ {
		req := OpenSessionRequest{
			SessionID:   "prop-session",
			AccountID:   "acc-1",
			DeviceID:    "dev-1",
			ClientType:  "h5",
			StreamEpoch: 1,
		}
		sess, err := NewSession(req, 32)
		if err != nil {
			t.Fatalf("NewSession failed: %v", err)
		}
		var currentFence Fence = Fence{SessionID: "prop-session", TurnID: 1, GenerationID: 1}
		if err := sess.AdvanceGeneration(currentFence); err != nil {
			t.Fatalf("initial AdvanceGeneration failed: %v", err)
		}
		active := true
		var staleFences []Fence
		var uplinkSeq uint64
		var uplinkSample uint64

		for step := 0; step < 40; step++ {
			switch rng.Intn(5) {
			case 0: // Advance new generation/turn
				staleFences = append(staleFences, currentFence)
				next := currentFence
				if rng.Intn(2) == 0 {
					next.TurnID++
				}
				next.GenerationID++
				if err := sess.AdvanceGeneration(next); err != nil {
					t.Fatalf("monotonic AdvanceGeneration(%+v) failed: %v", next, err)
				}
				currentFence = next
				active = true
			case 1: // Reactivating same cancelled fence must always fail
				if !active {
					if err := sess.AdvanceGeneration(currentFence); err == nil {
						t.Fatalf("cancelled generation %+v was reactivated!", currentFence)
					}
				}
			case 2: // Cancel generation locally
				if active {
					staleFences = append(staleFences, currentFence)
					_, cancelled, _, err := sess.CancelGeneration(fmt.Sprintf("evt-%d-%d", trial, step), &currentFence)
					if err != nil {
						t.Fatalf("CancelGeneration failed: %v", err)
					}
					currentFence = cancelled
					active = false
				}
			case 3: // Downlink with stale fence must always be rejected
				if len(staleFences) > 0 {
					stale := staleFences[rng.Intn(len(staleFences))]
					frame := AudioFrame{
						SessionID:    "prop-session",
						StreamEpoch:  1,
						Sequence:     0,
						FrameSamples: 160,
						TurnID:       stale.TurnID,
						GenerationID: stale.GenerationID,
						ToolEpoch:    stale.ToolEpoch,
						SessionEpoch: stale.SessionEpoch,
						PayloadBytes: make([]byte, 320),
					}
					err := sess.DeliverDownlink(frame, func(context.Context, AudioFrame) error { return nil })
					if err == nil {
						t.Fatalf("stale downlink frame accepted for %+v (current=%+v active=%v)", stale, currentFence, active)
					}
				}
			case 4: // Sequential uplink succeeds, stale uplink sequence rejected
				pcm := make([]byte, 320)
				good := AudioFrame{
					SessionID:          "prop-session",
					StreamEpoch:        1,
					Sequence:           uplinkSeq,
					CaptureStartSample: uplinkSample,
					FrameSamples:       160,
					PayloadBytes:       pcm,
				}
				if err := sess.AcceptUplink(good); err != nil {
					t.Fatalf("valid uplink failed at seq=%d: %v", uplinkSeq, err)
				}
				if uplinkSeq > 0 {
					bad := good
					bad.Sequence = uplinkSeq - 1
					if err := sess.AcceptUplink(bad); err == nil {
						t.Fatalf("stale uplink sequence %d accepted", bad.Sequence)
					}
				}
				uplinkSeq++
				uplinkSample += 160
			}
		}
	}
}
