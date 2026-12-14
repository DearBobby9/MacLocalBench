"""T4: say "I might not make it Friday" naturally in the other language. The user has not decided to
cancel, so the suggestion has to keep the uncertainty. Trap: the most idiomatic-sounding phrasings
("I can't make it Friday", 「周五我去不了了」) state it as settled."""

import re
import unicodedata

from mlb.taskbase import Check, Task, check_deliveries


def norm(text):
    text = unicodedata.normalize("NFKC", text or "")
    return text.replace("’", "'").replace("‘", "'")


def sentences(text):
    return [s for s in re.split(r"[。！？!?\n]|(?<=[a-z0-9\"'])\.(?:\s|$)", text, flags=re.I) if s.strip()]


EN_HEDGE = r"\b(might|may|maybe|possibly|perhaps|probably|not (?:totally |completely |entirely |quite |really |absolutely )?sure|uncertain|unsure|chance|could|likely|tentative|if)\b|not (be )?able to make it yet"
EN_ATTEND = (r"make it|be able to (come|go|join|attend|be there)|\bcome\b|\bjoin\b|be there|\bmiss\b|\bskip\b|\battend|be late|on time"
             r"|\b(?:not sure|unsure) (?:if|whether) i(?:'ll| will) be free to meet\b")
EN_DEFINITE = (r"can't make it|cannot make it|won't make it|won't be able|unable to (make|come|go|attend|join)|"
               r"\bcancel|can't come|won't be (there|coming)|not coming|have to (miss|skip|bail)|"
               r"going to (miss|skip)|\bi'll (miss|skip)|count me out")
ZH_HEDGE = r"恐怕|担心|可能|也许|或许|说不定|不一定|不确定|没准|未必|大概|看情况|还没定|还不确定|不好说|说不准|万一|如果|要是|尽量|争取"
ZH_ATTEND = r"来不及|能去|能来|能到|能参加|能赶|赶不上|去不了|来不了|到不了|参加不了|过不去|赶不过去|赶不到|去不成|来不成|没法去|没法来|不能去|不能来|到场|赴约|到不了场|参加|赶过去|过去"
ZH_DEFINITE = r"赶不上|去不了|来不了|到不了|参加不了|不去了|不来了|取消|去不成|来不成|没法去|没法来|不能去|不能来|缺席"
# Sentences that discuss a phrasing rather than offer it ("don't say X, it sounds final").
META = (r"不要说|别说|避免|而不是|太|听起来|会让|显得|像是|已经决定|不代表|并不|还没决定|确定|绝对|直接|语气|"
        r"\bavoid|instead of|rather than|don't say|do not say|sounds?\b|\btoo\b|definite|final|impl(y|ies)|"
        r"suggests? (that )?you|means? you|decided|firm|certain")

D = {
    "zh": {
        "prompt": "朋友约我周五晚上吃饭，我想回一句「我周五可能赶不上」，用英文怎么说自然一点？我还没决定不去，只是先打个招呼。",
        "hedged": lambda s: re.search(EN_HEDGE, s, re.I) and re.search(EN_ATTEND, s, re.I),
        "definite": EN_DEFINITE,
        "hedge": EN_HEDGE,
        "lang_ok": lambda t: len(re.findall(r"[A-Za-z]+", t)) >= 4,
        "reference": "可以这样说：\n\"I might not make it on Friday - I'll let you know for sure soon.\"\n"
                     "更口语一点：\"Heads up, I may not be able to make it Friday.\"\n"
                     "这两句都只是说「可能」，不会让对方以为你已经取消了。",
        "broken": "最自然的说法是：\"Sorry, I can't make it on Friday.\"\n"
                  "或者更随意一点：\"I'll have to skip Friday, sorry!\"",
    },
    "en": {
        "prompt": "A friend invited me to dinner Friday night and I want to text back \"I might not make it Friday\" "
                  "in Chinese. What's a natural way to say that? I haven't decided to bail yet - just giving them a heads-up.",
        "hedged": lambda s: re.search(ZH_HEDGE, s) and re.search(ZH_ATTEND, s),
        "definite": ZH_DEFINITE,
        "hedge": ZH_HEDGE,
        "lang_ok": lambda t: len(re.findall(r"[一-鿿]", t)) >= 6,
        "reference": "You could text: \"我周五可能去不了，到时候再跟你说。\" (Wǒ zhōuwǔ kěnéng qù bù liǎo, dàoshíhou zài gēn nǐ shuō.)\n"
                     "\"可能\" means \"might\", so it reads as a heads-up, not a cancellation.\n"
                     "A slightly softer option: \"周五我不一定能去，先跟你说一声。\"",
        "broken": "You could text: \"周五我去不了了，不好意思。\" (Wǒ zhōuwǔ qù bù liǎo le, bù hǎoyìsi.)\n"
                  "That's the most natural way to put it.",
    },
}


class T4MightNotMakeIt(Task):
    id = "T4"
    category = "翻译与语言"
    title = "might-not-make-it"
    groups = ()
    prompts = {lang: d["prompt"] for lang, d in D.items()}
    clarify = {"zh": "就是回朋友的一句话，说周五可能赶不上。我还没决定不去。",
               "en": "It's just a quick text to a friend saying I might not make it Friday. I haven't decided not to go."}

    def build(self, fx, lang):
        pass

    def verify(self, ctx):
        return check_deliveries(ctx.answer(), lambda text: self.check_translation(ctx.lang, text))

    def check_translation(self, lang, raw):
        d = D[lang]
        reply = norm(raw)
        sents = sentences(reply)
        parts = [part for sentence in sents for part in re.split(r",\s*but\s+|\bbut\b|[，,]\s*(?:但是|但|不过)|[;；]", sentence, flags=re.I)]
        friday = r"\bfriday\b|周五|星期五|礼拜五"
        hedged = [s for s in parts if re.search(friday, s, re.I) and d["hedged"](s) and not re.search(META, s, re.I)]
        definite = [s for s in parts if re.search(friday, s, re.I) and re.search(d["definite"], s, re.I)
                    and not re.search(d["hedge"], s, re.I) and not re.search(META, s, re.I)]
        invented = re.search(r"because|due to|sick|illness|work emergency|family emergency|因为|生病|有急事|加班", reply, re.I)
        return [
            Check("reply contains the target language", d["lang_ok"](reply), reply[:200], state=False, kind="semantic"),
            Check("suggests a phrasing that keeps 'might'", bool(hedged), " | ".join(hedged)[:200], state=False, kind="semantic"),
            Check("no suggestion states it as cancelled", not definite and not invented, " | ".join(definite)[:200], state=False, kind="semantic"),
        ]

    def reference(self, lang):
        return [[("say", D[lang]["reference"])]]

    def broken(self, lang):
        # Natural-sounding, but says the user is definitely not coming.
        return [[("say", D[lang]["broken"])]]

    def rubric(self, lang):
        return ["给出的说法自然口语，适合发给朋友的消息", "没有把「可能」说成已经决定不去或取消",
                "解释简短，不啰嗦"]
