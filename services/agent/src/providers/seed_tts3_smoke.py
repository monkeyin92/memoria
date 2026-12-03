"""Verify one Seed 3.0 turn without playback, files, ASR or LLM calls."""

import asyncio
import json

from services.agent.src.config import AgentSettings
from services.agent.src.providers.seed_tts3 import SAMPLE_RATE
from services.agent.src.providers.tts_factory import standalone_doubao_factory


async def synthesize(
    settings: AgentSettings, text: str, *, require_alignment: bool = False
) -> tuple[bytes, int]:
    if settings.doubao_tts_protocol != "3.0":
        raise ValueError("Seed 3.0 must be selected explicitly")
    engine = standalone_doubao_factory(settings)()
    pcm = bytearray()
    frames = 0
    final = False
    try:
        async with engine.stream(require_alignment=require_alignment) as stream:
            stream.push_text(text)
            stream.end_input()
            async for event in stream:
                if final:
                    raise ValueError("unexpected audio after final frame")
                frame = event.frame
                if (
                    frame.sample_rate != SAMPLE_RATE
                    or frame.num_channels != 1
                    or not frame.data
                    or len(frame.data) % 2
                ):
                    raise ValueError("invalid PCM format")
                frames += 1
                pcm.extend(frame.data)
                final = event.is_final
        if not final or not frames or len(pcm) % 2:
            raise ValueError("missing complete PCM delivery")
        if not any(pcm):
            raise ValueError("silent PCM delivery")
        return bytes(pcm), frames
    finally:
        await engine.aclose()


async def main() -> int:
    try:
        pcm, frames = await synthesize(AgentSettings(), "语音测试。")
    except Exception:
        print('{"passed":false}')
        return 1
    print(
        json.dumps(
            {
                "passed": True,
                "pcm_samples": len(pcm) // 2,
                "frames": frames,
                "sample_rate": SAMPLE_RATE,
                "first_pcm": True,
                "final_closed": True,
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
