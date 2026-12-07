"""영어 이름의 한글 읽기 ("Ben" → "벤").

순서 (앞에서 정해지면 끝):
  ① 직접 지정     people.en_reading: {Kaden: 케이든}
  ② 한글 이름     영어 이름이 한글 이름(보통 성을 뺀 이름)의 로마자 표기면 그 한글 ("Jimin" + 한지민 → "지민")
  ③ 사전          흔한 영어 이름의 표준 한글 표기 ("Chris" → "크리스")
  ④ 추정          철자 규칙으로 만든 근사값 ("Kaden" → "케이던") — 틀릴 수 있어 화면에 * 표시
Slack 프로필의 이름 발음이 있으면 그 값이 가장 먼저다 (directory 에서 처리).
외부 서비스 · 추가 패키지 없이 표준 라이브러리만 쓴다.
"""
from __future__ import annotations

import re
from functools import lru_cache

SOURCES = {"slack": "Slack 이름 발음", "override": "직접 지정", "korean": "한글 이름", "dict": "사전", "rule": "추정"}

# ---------------------------------------------------------------- ② 한글 이름의 로마자 표기와 비교
_INIT = [("g", "k"), ("kk", "gg", "k"), ("n",), ("d", "t"), ("tt", "dd"), ("r", "l"), ("m",), ("b", "p"), ("pp", "bb"),
         ("s", "sh"), ("ss", "s"), ("",), ("j", "ch"), ("jj",), ("ch", "c"), ("k",), ("t",), ("p", "f"), ("h",)]
_VOWEL = [("a",), ("ae", "e", "ai"), ("ya",), ("yae",), ("eo", "u", "o"), ("e",), ("yeo", "yu", "yo", "you"), ("ye",),
          ("o", "oh"), ("wa",), ("wae",), ("oe", "we"), ("yo",), ("u", "oo", "woo"), ("wo",), ("we",), ("wi",),
          ("yu", "yoo"), ("eu", "u"), ("ui", "ee", "i"), ("i", "ee", "y")]
_FINAL = [("",), ("k", "g"), ("k",), ("k",), ("n",), ("n",), ("n",), ("t", "d"), ("l", "r"), ("k",), ("m",), ("l",),
          ("l",), ("l",), ("p",), ("l",), ("m",), ("p", "b"), ("p",), ("t", "s"), ("t",), ("ng",), ("t",), ("t",),
          ("k",), ("t",), ("p",), ("t",)]
TWO_CHAR_SURNAMES = {"남궁", "황보", "제갈", "선우", "독고", "사공", "서문", "동방", "어금", "망절"}


@lru_cache(maxsize=None)
def _syllable_romans(ch: str) -> tuple[str, ...]:
    n = ord(ch) - 0xAC00
    i, v, f = n // 588, (n % 588) // 28, n % 28
    return tuple({a + b + c for a in _INIT[i] for b in _VOWEL[v] for c in _FINAL[f]})


def _romanizes(letters: str, syllables: str) -> bool:
    """letters 가 한글 syllables 의 로마자 표기(흔한 변형 포함)인지."""
    pos = {0}
    for ch in syllables:
        pos = {p + len(c) for p in pos for c in _syllable_romans(ch) if letters.startswith(c, p)}
        if not pos:
            return False
    return len(letters) in pos


def korean_reading(en: str, ko: str) -> str:
    """영어 이름이 한글 이름(성을 뺀 이름 · 성까지 포함)의 로마자 표기면 그 한글."""
    syl = "".join(c for c in (ko or "") if "가" <= c <= "힣")
    words = [w for w in re.split(r"[^a-z]+", (en or "").lower()) if w]
    if not syl or not words:
        return ""
    sur = 2 if len(syl) >= 3 and syl[:2] in TWO_CHAR_SURNAMES else 1
    given = syl[sur:] if len(syl) > sur else ""
    targets = ["".join(words)] + (words if len(words) > 1 else [])
    for hangul in (given, syl):
        for t in targets:
            if hangul and _romanizes(t, hangul):
                return hangul
    return ""


# ---------------------------------------------------------------- ③ 흔한 영어 이름 (외래어 표기법 · 널리 쓰는 표기)
NAMES = {
    "aaron": "에런", "adam": "애덤", "adrian": "에이드리언", "aiden": "에이든", "alan": "앨런", "albert": "앨버트",
    "alex": "알렉스", "alexander": "알렉산더", "alice": "앨리스", "allen": "앨런", "alvin": "앨빈", "amanda": "어맨다",
    "amber": "앰버", "amy": "에이미", "andrew": "앤드루", "andy": "앤디", "angela": "앤절라", "angie": "앤지",
    "anna": "애나", "anne": "앤", "annie": "애니", "anthony": "앤서니", "april": "에이프릴", "arthur": "아서",
    "ashley": "애슐리", "austin": "오스틴", "bella": "벨라", "ben": "벤", "benjamin": "벤저민", "benny": "베니",
    "bill": "빌", "billy": "빌리", "bob": "밥", "bobby": "바비", "brad": "브래드", "brandon": "브랜던",
    "brian": "브라이언", "bruce": "브루스", "bryan": "브라이언", "caleb": "케일럽", "calvin": "캘빈",
    "cameron": "캐머런", "carl": "칼", "carol": "캐럴", "caroline": "캐롤라인", "carrie": "캐리", "casey": "케이시",
    "catherine": "캐서린", "cathy": "캐시", "charles": "찰스", "charlie": "찰리", "chloe": "클로이", "chris": "크리스",
    "christian": "크리스천", "christina": "크리스티나", "christine": "크리스틴", "christopher": "크리스토퍼",
    "claire": "클레어", "cody": "코디", "colin": "콜린", "connor": "코너", "daisy": "데이지", "dan": "댄",
    "daniel": "대니얼", "danny": "대니", "david": "데이비드", "dean": "딘", "dennis": "데니스", "derek": "데릭",
    "diana": "다이애나", "dylan": "딜런", "eddie": "에디", "edward": "에드워드", "elena": "엘레나", "eli": "일라이",
    "elizabeth": "엘리자베스", "ella": "엘라", "ellen": "엘런", "elliot": "엘리엇", "emily": "에밀리", "emma": "에마",
    "eric": "에릭", "erica": "에리카", "erin": "에린", "ethan": "이선", "eugene": "유진", "eva": "에바",
    "evan": "에반", "eve": "이브", "felix": "펠릭스", "frank": "프랭크", "fred": "프레드", "gabriel": "게이브리얼",
    "george": "조지", "grace": "그레이스", "greg": "그레그", "hailey": "헤일리", "hannah": "해나", "harper": "하퍼",
    "harry": "해리", "helen": "헬렌", "henry": "헨리", "ian": "이언", "irene": "아이린", "isaac": "아이작",
    "isabella": "이저벨라", "ivy": "아이비", "jack": "잭", "jackson": "잭슨", "jacob": "제이컵", "jake": "제이크",
    "james": "제임스", "jamie": "제이미", "jane": "제인", "jason": "제이슨", "jay": "제이", "jean": "진",
    "jeff": "제프", "jenna": "제나", "jennifer": "제니퍼", "jenny": "제니", "jeremy": "제러미", "jerry": "제리",
    "jessica": "제시카", "jessie": "제시", "jim": "짐", "jimmy": "지미", "joan": "조앤", "joe": "조", "joel": "조엘",
    "john": "존", "johnny": "조니", "jonathan": "조너선", "jordan": "조던", "joseph": "조지프", "josh": "조시",
    "joshua": "조슈아", "joy": "조이", "judy": "주디", "julia": "줄리아", "julie": "줄리", "justin": "저스틴",
    "karen": "캐런", "kate": "케이트", "katie": "케이티", "keith": "키스", "kelly": "켈리", "ken": "켄",
    "kevin": "케빈", "kyle": "카일", "laura": "로라", "lauren": "로런", "leo": "레오", "leon": "레온", "liam": "리엄",
    "lily": "릴리", "linda": "린다", "lisa": "리사", "logan": "로건", "louis": "루이스", "lucas": "루카스",
    "lucy": "루시", "luke": "루크", "mark": "마크", "martin": "마틴", "mary": "메리", "mason": "메이슨", "matt": "맷",
    "matthew": "매슈", "max": "맥스", "megan": "메건", "mia": "미아", "michael": "마이클", "michelle": "미셸",
    "mike": "마이크", "molly": "몰리", "nancy": "낸시", "nathan": "네이선", "nick": "닉", "nicole": "니콜",
    "noah": "노아", "oliver": "올리버", "olivia": "올리비아", "oscar": "오스카", "owen": "오언", "patrick": "패트릭",
    "paul": "폴", "peter": "피터", "philip": "필립", "phillip": "필립", "rachel": "레이철", "ray": "레이",
    "rebecca": "리베카", "richard": "리처드", "rick": "릭", "robert": "로버트", "robin": "로빈", "ron": "론",
    "rose": "로즈", "roy": "로이", "ruby": "루비", "ryan": "라이언", "sam": "샘", "samuel": "새뮤얼", "sandy": "샌디",
    "sara": "세라", "sarah": "세라", "scott": "스콧", "sean": "숀", "sebastian": "세바스찬", "shawn": "숀",
    "simon": "사이먼", "sophia": "소피아", "sophie": "소피", "stella": "스텔라", "stephanie": "스테파니",
    "steve": "스티브", "steven": "스티븐", "sue": "수", "susan": "수전", "ted": "테드", "terry": "테리",
    "thomas": "토머스", "tiffany": "티파니", "tim": "팀", "timothy": "티머시", "tina": "티나", "tom": "톰",
    "tommy": "토미", "tony": "토니", "tyler": "타일러", "victor": "빅터", "vincent": "빈센트", "violet": "바이올렛",
    "vivian": "비비안", "walter": "월터", "wayne": "웨인", "wendy": "웬디", "will": "윌", "william": "윌리엄",
    "zack": "잭", "zoe": "조이",
    # 더 많은 이름
    "abby": "애비", "abigail": "애비게일", "ace": "에이스", "addison": "애디슨", "aidan": "에이든", "alana": "앨래나",
    "alec": "알렉", "alexa": "알렉사", "alexis": "알렉시스", "alfred": "앨프리드", "ali": "알리", "alicia": "앨리샤",
    "allison": "앨리슨", "ally": "앨리", "andre": "앙드레", "andrea": "앤드리아", "angel": "에인절", "anita": "아니타",
    "annabel": "애너벨", "archie": "아치", "aria": "아리아", "ariel": "에어리얼", "arnold": "아널드", "asher": "애셔",
    "ava": "에이바", "bailey": "베일리", "barry": "배리", "beck": "벡", "becky": "베키", "ben": "벤", "benson": "벤슨",
    "beth": "베스", "betty": "베티", "blake": "블레이크", "bonnie": "보니", "brady": "브래디", "brenda": "브렌다",
    "brent": "브렌트", "brett": "브렛", "brooke": "브룩", "brooklyn": "브루클린", "bryce": "브라이스", "bud": "버드",
    "buddy": "버디", "candy": "캔디", "carlos": "카를로스", "carter": "카터", "cecilia": "세실리아", "celine": "셀린",
    "chad": "채드", "chance": "챈스", "chandler": "챈들러", "charlotte": "샬럿", "chase": "체이스", "cherry": "체리",
    "chester": "체스터", "chuck": "척", "cindy": "신디", "clara": "클라라", "clark": "클라크", "claude": "클로드",
    "clay": "클레이", "cliff": "클리프", "clint": "클린트", "cole": "콜", "cooper": "쿠퍼", "corey": "코리",
    "craig": "크레이그", "crystal": "크리스털", "curtis": "커티스", "dale": "데일", "dalton": "돌턴", "damon": "데이먼",
    "dana": "데이나", "darren": "대런", "dave": "데이브", "dawn": "돈", "debbie": "데비", "declan": "데클런",
    "denise": "드니즈", "dex": "덱스", "dexter": "덱스터", "dominic": "도미닉", "don": "돈", "donald": "도널드",
    "donna": "도나", "doris": "도리스", "doug": "더그", "douglas": "더글러스", "drew": "드루", "duke": "듀크",
    "dustin": "더스틴", "dwayne": "드웨인", "earl": "얼", "easton": "이스턴", "ed": "에드", "eden": "에덴",
    "edgar": "에드거", "edison": "에디슨", "edwin": "에드윈", "eileen": "아일린", "elaine": "일레인", "elijah": "일라이자",
    "eliot": "엘리엇", "elise": "엘리스", "eliza": "일라이자", "ellie": "엘리", "elsa": "엘사", "elvis": "엘비스",
    "emilia": "에밀리아", "emmett": "에밋", "enoch": "이녹", "eden ": "에덴", "esther": "에스더", "ezra": "에즈라",
    "faith": "페이스", "finn": "핀", "fiona": "피오나", "floyd": "플로이드", "flora": "플로라", "frances": "프랜시스",
    "francis": "프랜시스", "freddie": "프레디", "gary": "게리", "gavin": "개빈", "gemma": "젬마", "gene": "진",
    "gerald": "제럴드", "gina": "지나", "glen": "글렌", "glenn": "글렌", "gloria": "글로리아", "gordon": "고든",
    "grant": "그랜트", "gwen": "그웬", "hank": "행크", "hans": "한스", "harold": "해럴드", "harrison": "해리슨",
    "hayden": "헤이든", "hazel": "헤이즐", "heather": "헤더", "hector": "헥터", "heidi": "하이디", "holly": "홀리",
    "hope": "호프", "howard": "하워드", "hudson": "허드슨", "hugh": "휴", "hugo": "휴고", "hunter": "헌터",
    "iris": "아이리스", "isabel": "이저벨", "ivan": "이반", "jace": "제이스", "jacky": "재키", "jackie": "재키",
    "jade": "제이드", "jaden": "제이든", "jayden": "제이든", "jeanne": "잔", "jed": "제드", "jen": "젠",
    "jeremiah": "제러마이아", "jess": "제스", "jesse": "제시", "jill": "질", "joanna": "조애나", "jodie": "조디",
    "joey": "조이", "jonas": "조나스", "jose": "호세", "josephine": "조지핀", "joyce": "조이스", "jude": "주드",
    "jules": "줄스", "june": "준", "juno": "주노", "kai": "카이", "kane": "케인", "karl": "칼", "kathy": "캐시",
    "katherine": "캐서린", "kay": "케이", "kayla": "케일라", "kelvin": "켈빈", "kenny": "케니", "kent": "켄트",
    "kim ": "킴", "kirk": "커크", "kris": "크리스", "kurt": "커트", "lance": "랜스", "lana": "라나", "larry": "래리",
    "leah": "레아", "lee": "리", "leila": "레일라", "lena": "레나", "leonard": "레너드", "levi": "리바이",
    "lewis": "루이스", "lincoln": "링컨", "liz": "리즈", "lloyd": "로이드", "lois": "로이스", "lola": "롤라",
    "lorraine": "로레인", "louise": "루이즈", "luis": "루이스", "luna": "루나", "lydia": "리디아", "lynn": "린",
    "mabel": "메이블", "madison": "매디슨", "maggie": "매기", "mandy": "맨디", "marco": "마르코", "marcus": "마커스",
    "margaret": "마거릿", "maria": "마리아", "marie": "마리", "marilyn": "메릴린", "mario": "마리오", "marshall": "마셜",
    "marvin": "마빈", "matthias": "마티아스", "maurice": "모리스", "maya": "마야", "melissa": "멀리사", "melody": "멜로디",
    "mickey": "미키", "miles": "마일스", "milo": "마일로", "miranda": "미랜다", "mitchell": "미첼", "monica": "모니카",
    "morgan": "모건", "nate": "네이트", "neil": "닐", "nelson": "넬슨", "neo": "네오", "nina": "니나", "noel": "노엘",
    "nolan": "놀런", "nora": "노라", "norman": "노먼", "olive": "올리브", "otto": "오토", "paige": "페이지",
    "pam": "팸", "pamela": "패멀라", "parker": "파커", "pat": "팻", "patricia": "퍼트리샤", "peggy": "페기",
    "penny": "페니", "percy": "퍼시", "perry": "페리", "phil": "필", "phoebe": "피비", "pierce": "피어스",
    "piper": "파이퍼", "preston": "프레스턴", "quinn": "퀸", "ralph": "랠프", "randy": "랜디", "raymond": "레이먼드",
    "reed": "리드", "regina": "리자이나", "rex": "렉스", "rhea": "레아", "ricky": "리키", "riley": "라일리",
    "rita": "리타", "rob": "롭", "robbie": "로비", "roger": "로저", "roland": "롤런드", "ronald": "로널드",
    "ronnie": "로니", "rosa": "로자", "ross": "로스", "rowan": "로언", "russell": "러셀", "ruth": "루스",
    "sally": "샐리", "sandra": "샌드라", "scarlett": "스칼릿", "seth": "세스", "shane": "셰인", "sharon": "섀런",
    "sheldon": "셸던", "shelly": "셸리", "sid": "시드", "sky": "스카이", "skyler": "스카일러", "sonia": "소니아",
    "sonny": "서니", "spencer": "스펜서", "stan": "스탠", "stanley": "스탠리", "stephen": "스티븐", "stuart": "스튜어트",
    "sunny": "서니", "sydney": "시드니", "sylvia": "실비아", "tammy": "태미", "tara": "타라", "taylor": "테일러",
    "teddy": "테디", "teresa": "테레사", "theo": "테오", "theodore": "시어도어", "tobias": "토비아스", "toby": "토비",
    "todd": "토드", "tracy": "트레이시", "travis": "트래비스", "trevor": "트레버", "troy": "트로이", "tucker": "터커",
    "valerie": "밸러리", "vanessa": "버네사", "vera": "베라", "veronica": "베로니카", "vicky": "비키",
    "victoria": "빅토리아", "vince": "빈스", "wade": "웨이드", "warren": "워런", "wes": "웨스", "wesley": "웨슬리",
    "whitney": "휘트니", "willy": "윌리", "wilson": "윌슨", "winnie": "위니", "wyatt": "와이엇", "xavier": "재비어",
    "yvonne": "이번", "zach": "잭", "zachary": "재커리", "zane": "제인", "zion": "자이언", "zara": "자라",
    "harvey": "하비", "kaden": "케이든", "jasper": "재스퍼", "jude ": "주드", "remy": "레미", "rio": "리오",
    "rocky": "로키", "woody": "우디", "yuri": "유리", "brandy": "브랜디", "colton": "콜턴", "griffin": "그리핀",
}
NAMES = {k.strip(): v for k, v in NAMES.items()}

# ---------------------------------------------------------------- ④ 철자 규칙 (근사값)
CHO = "ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ"
JUNG = "ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ"
JONG = ["", "ㄱ", "ㄲ", "ㄳ", "ㄴ", "ㄵ", "ㄶ", "ㄷ", "ㄹ", "ㄺ", "ㄻ", "ㄼ", "ㄽ", "ㄾ", "ㄿ", "ㅀ", "ㅁ", "ㅂ", "ㅄ",
        "ㅅ", "ㅆ", "ㅇ", "ㅈ", "ㅊ", "ㅋ", "ㅌ", "ㅍ", "ㅎ"]
_W = {"ㅏ": "ㅘ", "ㅐ": "ㅝ", "ㅔ": "ㅞ", "ㅣ": "ㅟ", "ㅓ": "ㅝ", "ㅗ": "ㅝ", "ㅜ": "ㅜ", "ㅡ": "ㅜ"}
_Y = {"ㅏ": "ㅑ", "ㅐ": "ㅒ", "ㅔ": "ㅖ", "ㅗ": "ㅛ", "ㅜ": "ㅠ", "ㅓ": "ㅕ", "ㅣ": "ㅣ", "ㅡ": "ㅣ"}
_VOWELS = "aeiouy"
# 받침으로 쓸 수 있는 소리 (그 밖의 자음은 뒤에 ㅡ 를 붙여 따로 읽음)
_BATCHIM = {"ㄴ": "ㄴ", "ㅁ": "ㅁ", "ㄹ": "ㄹ", "NG": "ㅇ"}
_SHORT_FINAL = {"ㅋ": "ㄱ", "ㅍ": "ㅂ", "ㅌ": "ㅅ", "ㅂ": "ㅂ"}  # 짧은 모음 뒤 낱말 끝 (Rick 릭 · Bob 밥 · Kit 킷)


def _compose(cho: str, jung: str, jong: str = "") -> str:
    return chr(0xAC00 + (CHO.index(cho) * 21 + JUNG.index(jung)) * 28 + JONG.index(jong))


def _phonemes(w: str) -> list:
    """철자 → 소리 목록. 자음은 ("C", 자모), 모음은 ("V", [모음, ...]) — 모음이 둘이면 두 음절 (ai → 에이)."""
    out, i, n = [], 0, len(w)
    first_vowel = True

    def vowel_next(k):
        return k < n and w[k] in _VOWELS

    while i < n:
        c, rest = w[i], w[i:]
        if c in _VOWELS and not (c == "y" and vowel_next(i + 1)):
            if c == "e" and i == n - 1 and n > 3 and out and out[-1][0] == "C":  # 끝의 묵음 e
                break
            if c in "aeiou" and w[i + 1:i + 2] == "r" and not vowel_next(i + 2):
                out.append(("V", ["ㅏ"] if c == "a" else (["ㅗ"] if c == "o" else ["ㅓ"])))
                i += 2
                first_vowel = False
                continue
            if rest in ("ey", "ie", "y") and not first_vowel:  # 끝의 -ey · -ie · -y → 이 (Riley · Harvey)
                out.append(("V", ["ㅣ"]))
                break
            if rest == "ai":
                out.append(("V", ["ㅏ", "ㅣ"]))
                break
            for pat, v in (("eau", ["ㅗ"]), ("ee", ["ㅣ"]), ("ea", ["ㅣ"]), ("ie", ["ㅣ"]), ("oo", ["ㅜ"]),
                           ("ou", ["ㅏ", "ㅜ"]), ("ow", ["ㅗ"]), ("oa", ["ㅗ"]), ("au", ["ㅗ"]), ("aw", ["ㅗ"]),
                           ("oi", ["ㅗ", "ㅣ"]), ("oy", ["ㅗ", "ㅣ"]), ("ai", ["ㅔ", "ㅣ"]), ("ay", ["ㅔ", "ㅣ"]),
                           ("ei", ["ㅔ", "ㅣ"]), ("ey", ["ㅔ", "ㅣ"]), ("ue", ["ㅜ"]), ("ew", ["ㅜ"])):
                if rest.startswith(pat):
                    out.append(("V", v))
                    i += len(pat)
                    break
            else:
                nxt = w[i + 1] if i + 1 < n else ""
                open_syl = nxt and nxt not in _VOWELS and vowel_next(i + 2) and w[i + 2:i + 3] != "y" or (
                    nxt and nxt not in _VOWELS and w[i + 2:] == "e")
                prev = out[-1][1] if out and out[-1][0] == "C" else ""
                if c == "a":
                    if first_vowel and open_syl:
                        v = ["ㅔ", "ㅣ"]
                    elif first_vowel and nxt:
                        v = ["ㅐ"]
                    else:
                        v = ["ㅓ"] if nxt in ("n", "l") and w[i + 2:] == "" else ["ㅏ"]  # Nolan 놀런
                elif c == "e":
                    v = ["ㅔ"] if first_vowel else (["ㅓ"] if nxt in ("n", "l") else ["ㅔ"])
                elif c == "i":
                    v = ["ㅏ", "ㅣ"] if first_vowel and open_syl and w[i + 2:] == "e" else ["ㅣ"]
                elif c == "o":
                    v = ["ㅡ"] if not first_vowel and w[i + 1:] == "n" else ["ㅗ"]  # -son → 슨
                elif c == "u":
                    if i == n - 1 or (prev in ("L", "ㄹ", "ㅈ") and open_syl):
                        v = ["ㅜ"]
                    elif first_vowel and open_syl:
                        v = ["ㅠ"]  # Hugo 휴고
                    else:
                        v = ["ㅓ"]
                else:  # y (모음)
                    v = ["ㅣ"]
                out.append(("V", v))
                i += 1
            first_vowel = False
            continue
        for pat, cs in (("tch", ["ㅊ"]), ("sch", ["ㅅ", "ㅋ"]), ("sh", ["SH"]), ("ch", ["ㅊ"]), ("th", ["ㅅ"]),
                        ("ph", ["ㅍ"]), ("ck", ["ㅋ"]), ("gh", []), ("wh", ["W"]), ("qu", ["QW"]), ("ng", ["NG"]),
                        ("kn", ["ㄴ"]), ("ll", ["L"])):
            if rest.startswith(pat):
                out += [("C", x) for x in cs]
                i += len(pat)
                break
        else:
            nxt = w[i + 1] if i + 1 < n else ""
            m = {"b": "ㅂ", "d": "ㄷ", "f": "ㅍ", "h": "ㅎ", "j": "ㅈ", "k": "ㅋ", "l": "L", "m": "ㅁ", "n": "ㄴ",
                 "p": "ㅍ", "r": "ㄹ", "s": "ㅅ", "t": "ㅌ", "v": "ㅂ", "w": "W", "y": "Y", "z": "ㅈ"}
            if c == "c":
                cs = ["ㅅ"] if nxt in ("e", "i", "y") else ["ㅋ"]
            elif c == "g":
                cs = ["ㅈ"] if nxt in ("e", "y") else ["ㄱ"]
            elif c == "x":
                cs = ["X"]
            elif c in m and not (c == nxt and c not in "l"):  # 겹자음은 하나로 (tt · ss …)
                cs = [m[c]]
            else:
                cs = []
            out += [("C", x) for x in cs]
            i += 1
    return out


def _assemble(ph: list) -> str:
    syl: list[list] = []  # [초성, 중성, 종성]
    i, n = 0, len(ph)
    while i < n:
        kind, val = ph[i]
        if kind == "V":
            for k, v in enumerate(val):
                if k == 0 and syl and syl[-1][1] is None:
                    init = syl[-1][0]
                    if init == "W":
                        syl[-1] = ["ㅇ", _W.get(v, v), ""]
                    elif init == "Y":
                        syl[-1] = ["ㅇ", _Y.get(v, v), ""]
                    elif init == "QW":
                        syl[-1] = ["ㅋ", _W.get(v, v), ""]
                    elif init == "SH":
                        syl[-1] = ["ㅅ", _Y.get(v, v) if v != "ㅣ" else "ㅣ", ""]
                    else:
                        syl[-1][1] = v
                else:
                    syl.append(["ㅇ", v, ""])
            i += 1
            continue
        nxt_v = i + 1 < n and ph[i + 1][0] == "V"
        last_open = syl and syl[-1][1] is not None and not syl[-1][2]
        if val == "L":  # l: 모음 앞이면 앞 받침 ㄹ + 첫소리 ㄹ (Ella 엘라 · Mila 밀라), 아니면 받침 ㄹ
            if last_open:
                syl[-1][2] = "ㄹ"
            if nxt_v:
                syl.append(["ㄹ", None, ""])
            elif not last_open:
                syl.append(["ㄹ", "ㅡ", ""])
            i += 1
            continue
        if val == "X":  # x: 앞 받침 ㄱ + ㅅ (Rex 렉스 · Alexa 알렉사)
            if last_open:
                syl[-1][2] = "ㄱ"
            else:
                syl.append(["ㅋ", "ㅡ", ""])
            syl.append(["ㅅ", None if nxt_v else "ㅡ", ""])
            i += 1
            continue
        if val == "NG" and nxt_v:  # ng + 모음: 받침 ㅇ + 다음 음절 (Kangin 강인)
            if last_open:
                syl[-1][2] = "ㅇ"
            syl.append(["ㅇ", None, ""])
        elif nxt_v:
            syl.append([val, None, ""])
        elif last_open and val in _BATCHIM:
            syl[-1][2] = _BATCHIM[val]
        elif last_open and i == n - 1 and val in _SHORT_FINAL and len(ph) > 1 and len(ph[i - 1][1]) == 1:
            syl[-1][2] = _SHORT_FINAL[val]
        else:
            init = {"W": "ㅇ", "Y": "ㅇ", "SH": "ㅅ", "NG": "ㅇ", "QW": "ㅋ"}.get(val, val)
            vow = "ㅜ" if val == "W" else ("ㅣ" if val in ("SH", "ㅈ", "ㅊ", "Y") else "ㅡ")
            syl.append([init, vow, ""])
        i += 1
    alias = {"W": "ㅇ", "Y": "ㅇ", "SH": "ㅅ", "NG": "ㅇ", "QW": "ㅋ", "X": "ㅅ", "L": "ㄹ"}
    return "".join(_compose(alias.get(c, c), v or "ㅡ", f) for c, v, f in syl)


def rule_reading(en: str) -> str:
    words = [w for w in re.split(r"[^a-z]+", (en or "").lower()) if w]
    try:
        return " ".join(_assemble(_phonemes(w)) for w in words if w)
    except (ValueError, IndexError):  # 규칙이 못 다루는 철자 — 추정 없이 비워 둠 (화면이 깨지지 않게)
        return ""


# ---------------------------------------------------------------- 진입점
@lru_cache(maxsize=4096)
def _reading(en: str, ko: str, overrides: tuple) -> tuple[str, str]:
    key = en.strip().lower()
    ov = dict(overrides)
    if key in ov:
        return ov[key], "override"
    k = korean_reading(en, ko)
    if k:
        return k, "korean"
    words = [w for w in re.split(r"[^a-z]+", key) if w]
    if not words:
        return "", ""
    # 낱말마다: 사전에 있으면 사전, 없으면 추정 (하나라도 추정이면 전체를 추정으로 표시)
    parts = [NAMES.get(w) or rule_reading(w) for w in words]
    return " ".join(parts), ("dict" if all(w in NAMES for w in words) else "rule")


def reading(en: str, ko: str = "", overrides: dict | None = None) -> tuple[str, str]:
    """영어 이름 → (한글 읽기, 출처 키). 출처: override · korean · dict · rule (SOURCES 참고)."""
    if not (en or "").strip() or not re.search(r"[A-Za-z]", en):
        return "", ""
    ov = tuple(sorted((str(k).strip().lower(), str(v).strip()) for k, v in (overrides or {}).items() if k and v))
    return _reading(en, ko or "", ov)
