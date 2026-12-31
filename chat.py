"""Prompt for a requested joke when Front V4 returned only an acknowledgement."""
import re


# Match a request clause rather than every mention of “笑话” (e.g. “我讲个笑话给你听”).
REQUEST = re.compile(
    r"(?:^|[。！？!?，,；;])\s*(?:那你|你|那)?(?:能不能|能|可以|请|麻烦)?"
    r"(?:给我|帮我|为我|我想让你|我想)?(?:再)?(?:来|讲|说|编|分享|听)"
    r"[^。！？!?，,；;]{0,24}?(?:笑话|段子)(?:给我听|听听|逗我开心)?[吧吗呀啊呗嘛]?"
    r"(?=$|[。！？!?，,；;\s])"
)
FILLER = re.compile(
    r"好的?|好[啊呀哇嘞]|行[啊呀]?|当然(?:可以)?|可以[啊呀]?|没问题|没关系|"
    r"(?:我|你|咱们|我们)?(?:这就|现在|马上|再)?(?:给你|为你|跟你)?(?:来|讲|说|听|分享|编)+"
    r"(?:一?[个则段])?(?:有趣的|好玩的|好笑的|关于[\w]{1,16}的|小|冷|短)?(?:笑话|段子)?(?:给你听)?|"
    r"(?:这个|这则)?(?:笑话|段子)(?:挺有意思的|很好笑|真有趣)?|[那就吧啊呀呢啦嘛哦嗯]"
)


def joke_requested(text, history):
    request = REQUEST.search(text)
    if request:
        return not re.search(r"(?:算了|不用(?:了|讲|说)|别(?:讲|说)|不想听)", text[request.end():])
    again = re.fullmatch(r"(?:那|请|你)?再(?:来|讲|说)(?:一)?个(?:吧)?[。？！，!?\s]*", text.strip())
    return bool(again and history and REQUEST.search(history[-1][0]))


def only_acknowledges_joke(text):
    words = re.sub(r"[\W_]+", "", text)
    return not FILLER.sub("", words)


def joke_prompt(request):
    return (f"听众说：「{request}」请直接讲一个符合这个要求的完整笑话。"
            "用两三句口语，第一句铺垫场景，最后一句说出意料之外的包袱。"
            "直接从笑话正文开始，换一个前面没讲过的。")
