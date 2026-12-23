"""One fictional test story and its translations, written by hand (not AI output)."""

from __future__ import annotations

SOURCE_TITLE = "Fable delayed to February 2027 on PS5, Xbox Series X|S and PC"
SOURCE_BODY = (
    "Playground Games has delayed Fable to February 18, 2027. The studio said it needs more time "
    "to polish the game. About 12,500 players took part in a test, and 25% of them finished it."
)
SUMMARY = (
    "Playground Games has delayed Fable to February 18, 2027. The studio says it needs more time "
    "to polish the game. About 12,500 players took part in a test, and 25% of them finished it."
)
DRAFT = {
    "title": SOURCE_TITLE,
    "summary": SUMMARY,
    "event_type": "delay",
    "platforms": ["PS5", "Xbox Series X|S", "PC"],
    "release": {"year": 2027, "month": 2, "day": 18, "evidence": "Fable to February 18, 2027"},
    "names": [
        {"name": "Fable", "kind": "game"},
        {"name": "Playground Games", "kind": "studio"},
    ],
    "claims": [
        {
            "text": "Fable was delayed to February 18, 2027.",
            "evidence": "Playground Games has delayed Fable to February 18, 2027.",
        }
    ],
    "importance": {"significance": 8, "audience": 8, "rarity": 3},
}
P = "PS5, Xbox Series X|S"
TRANSLATIONS: dict[str, tuple[str, str]] = {
    "fa": (
        "عرضهٔ Fable برای PS5، Xbox Series X|S و PC به فوریهٔ ۲۰۲۷ موکول شد",
        "Playground Games عرضهٔ Fable را به ۱۸ فوریهٔ ۲۰۲۷ موکول کرد. این استودیو می‌گوید برای "
        "صیقل دادن بازی به زمان بیشتری نیاز دارد. حدود ۱۲٬۵۰۰ بازیکن در یک آزمایش شرکت کردند و "
        "۲۵٪ آن‌ها بازی را به پایان رساندند.",
    ),
    "ru": (
        f"Выход Fable на {P} и PC перенесён на февраль 2027 года",
        "Playground Games перенесла выход Fable на 18 февраля 2027 года. Студия говорит, что ей "
        "нужно больше времени на доработку игры. В тестировании участвовали около 12 500 игроков, "
        "и 25% из них прошли игру до конца.",
    ),
    "ar": (
        "تأجيل لعبة Fable إلى فبراير 2027 على PS5 وXbox Series X|S وPC",
        "أجّل استوديو Playground Games إصدار لعبة Fable إلى 18 فبراير 2027. ويقول الاستوديو إنه "
        "يحتاج إلى مزيد من الوقت لصقل اللعبة. وشارك نحو 12,500 لاعب في اختبار، وأنهى 25% منهم "
        "اللعبة.",
    ),
    "zh": (
        "《Fable》PS5、Xbox Series X|S 和 PC 版延期至2027年2月",
        "Playground Games 将《Fable》延期至2027年2月18日。工作室表示需要更多时间来打磨游戏。约1.25万名"
        "玩家参加了测试，其中25%的人通关。",
    ),
    "uz": (
        f"Fable o‘yinining {P} va PC uchun chiqishi 2027-yil fevralga ko‘chirildi",
        "Playground Games Fable o‘yinining chiqishini 2027-yil 18-fevralga ko‘chirdi. Studiya "
        "o‘yinni sayqallash uchun ko‘proq vaqt kerakligini aytmoqda. Sinovda 12 500 ga yaqin "
        "o‘yinchi qatnashdi va ularning 25 foizi o‘yinni tugatdi.",
    ),
    "es": (
        f"Fable se retrasa a febrero de 2027 en {P} y PC",
        "Playground Games ha retrasado Fable al 18 de febrero de 2027. El estudio dice que "
        "necesita más tiempo para pulir el juego. Unos 12.500 jugadores participaron en una "
        "prueba y el 25 % de ellos lo terminó.",
    ),
    "uk": (
        f"Вихід Fable на {P} і PC перенесено на лютий 2027 року",
        "Playground Games перенесла вихід Fable на 18 лютого 2027 року. Студія каже, що їй "
        "потрібно більше часу, щоб відшліфувати гру. У тестуванні взяли участь близько 12 500 "
        "гравців, і 25% з них пройшли гру до кінця.",
    ),
    "fr": (
        f"Fable est repoussé à février 2027 sur {P} et PC",
        "Playground Games a repoussé Fable au 18 février 2027. Le studio dit avoir besoin de plus "
        "de temps pour peaufiner le jeu. Environ 12 500 joueurs ont participé à un test, et 25 % "
        "d'entre eux l'ont terminé.",
    ),
    "id": (
        f"Fable ditunda ke Februari 2027 di {P} dan PC",
        "Playground Games menunda Fable ke 18 Februari 2027. Studio itu mengatakan bahwa mereka "
        "membutuhkan lebih banyak waktu untuk menyempurnakan game ini. Sekitar 12.500 pemain "
        "mengikuti uji coba, dan 25% dari mereka menamatkannya.",
    ),
    "de": (
        f"Fable erscheint erst im Februar 2027 für {P} und PC",
        "Playground Games hat Fable auf den 18. Februar 2027 verschoben. Das Studio braucht nach "
        "eigenen Angaben mehr Zeit für den Feinschliff. Rund 12.500 Spieler nahmen an einem Test "
        "teil, und 25 % von ihnen haben das Spiel beendet.",
    ),
    "pt": (
        f"Fable é adiado para fevereiro de 2027 no {P} e PC",
        "A Playground Games adiou Fable para 18 de fevereiro de 2027. O estúdio diz que precisa "
        "de mais tempo para polir o jogo. Cerca de 12.500 jogadores participaram de um teste, e "
        "25% deles terminaram o jogo.",
    ),
    "tr": (
        f"Fable'ın {P} ve PC sürümü Şubat 2027'ye ertelendi",
        "Playground Games, Fable'ı 18 Şubat 2027 tarihine erteledi. Stüdyo, oyunu cilalamak için "
        "daha fazla zamana ihtiyacı olduğunu söylüyor. Yaklaşık 12.500 oyuncu bir teste katıldı "
        "ve bunların %25'i oyunu bitirdi.",
    ),
}
