"""
The library of support answers that reply drafts learn from.

What is pinned: a question finds answers by shared words in any Russian word
form (that is the whole reason for full-text search over LIKE), pinned
answers come first, a question of stop words finds nothing rather than
everything, and the cap drops only the oldest unpinned answers.
"""

from tgvpn_shared.db import SupportAssistRepository
from tgvpn_shared.db import support_assist as module
from tgvpn_shared.db.pool import get_pool

repo = SupportAssistRepository()


async def test_a_question_finds_answers_by_shared_words_in_any_form():
    await repo.add_example("Не работает ютуб на телефоне", "Переключите сервер на «Автосервер».", False)
    await repo.add_example("Как оплатить подписку картой", "Оплата в боте, кнопка «Купить».", False)

    found = await repo.similar("ютуб не грузится на телефонах", 4)

    assert [row["answer"] for row in found] == ["Переключите сервер на «Автосервер»."]


async def test_a_pinned_answer_comes_before_a_closer_unpinned_one():
    await repo.add_example("Не работает интернет через впн, ничего не грузится", "Обычный ответ", False)
    pinned = await repo.add_example("Не работает впн", "Эталонный ответ", False)
    assert await repo.pin(pinned)

    found = await repo.similar("не работает впн, ничего не грузится", 4)

    assert found[0]["answer"] == "Эталонный ответ" and found[0]["pinned"] is True


async def test_a_question_of_stop_words_finds_nothing():
    await repo.add_example("Не работает впн", "Ответ", False)
    assert await repo.similar("и в на не", 4) == []
    assert await repo.similar("   ", 4) == []


async def test_pinning_an_answer_that_is_gone_says_so():
    assert await repo.pin(987654) is False


async def test_beyond_the_cap_only_the_oldest_unpinned_answers_go(monkeypatch):
    monkeypatch.setattr(module, "KEEP_UNPINNED", 3)
    keep = await repo.add_example("старый эталон", "a", False)
    await repo.pin(keep)
    ids = [await repo.add_example(f"вопрос {n}", "a", False) for n in range(5)]

    pool = await get_pool()
    left = [row["id"] for row in await pool.fetch("SELECT id FROM support_assist_examples ORDER BY id")]

    assert left == [keep] + ids[-3:]
