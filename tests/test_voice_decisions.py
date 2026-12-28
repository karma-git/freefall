"""Starting on a partial requires both judgments from the decider."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall.audio import FakeSTT, VoicePipeline
from freefall.decide import Answer

ADDRESSED = Answer("addressed_to_agent", "predicate", probability=0.95)
COMPLETE = Answer("intent_complete", "predicate", probability=0.8)


@pytest.mark.parametrize("addressed", [False, True])
def test_incomplete_partial_leaves_the_final_transcript_to_be_judged(addressed):
    partial = "open my notes app"
    final = partial + (" please" if addressed else " is what she said")
    verdict = Answer("addressed_to_agent", "predicate", probability=0.9 if addressed else 0.1)
    decide = AsyncMock(side_effect=[[COMPLETE], [verdict]])
    intents, finals = [], []

    async def run():
        judged = asyncio.Event()

        class ObservedPipeline(VoicePipeline):
            async def _addressed(self, text, partial=False):
                result = await super()._addressed(text, partial)
                if partial:
                    judged.set()
                return result

        async def chunks():
            for _ in range(2):
                yield b"\x40\x1f" * 1440, 16_000
            # End speech only after the partial has had its chance to fire.
            await judged.wait()
            yield bytes(16_000), 16_000

        pipe = ObservedPipeline(
            SimpleNamespace(transcribe=AsyncMock(side_effect=[partial, final])),
            SimpleNamespace(decide=decide),
            partial_every_s=0,
            on_intent=intents.append,
            on_final=finals.append,
        )
        await pipe.run(chunks())

    asyncio.run(asyncio.wait_for(run(), 2))
    assert [c.kwargs["text"] for c in decide.await_args_list] == [partial, final]
    assert intents == finals == ([final] if addressed else [])


@pytest.mark.parametrize(
    "answers, partial, expected",
    [
        ([ADDRESSED], True, None),
        ([ADDRESSED, ADDRESSED], True, None),
        ([ADDRESSED, COMPLETE, COMPLETE], True, None),
        ([ADDRESSED, Answer("intent_complete", "predicate")], True, None),
        ([ADDRESSED, Answer("intent_complete", "predicate", float("nan"))], True, None),
        ([ADDRESSED, Answer("intent_complete", "score", 0.9)], True, None),
        ([COMPLETE], False, None),
        ([Answer("addressed_to_agent", "predicate", True)], False, None),
        ([Answer("addressed_to_agent", "predicate", 1.1)], False, None),
        ([Answer("addressed_to_agent", "predicate", 0.0)], False, 0.0),
        ([COMPLETE, ADDRESSED], True, 0.8),
    ],
)
def test_voice_requires_one_probability_per_question(answers, partial, expected):
    pipe = VoicePipeline(FakeSTT(""), SimpleNamespace(decide=AsyncMock(return_value=answers)))
    probability, _ = asyncio.run(pipe._addressed("open my notes app", partial))
    assert probability == expected
