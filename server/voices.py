"""Curated Kokoro voice catalogue (American + British English only)."""

VOICES = [
    # American female
    {"id": "af_heart",    "name": "Heart",    "gender": "female", "accent": "American", "grade": "A"},
    {"id": "af_bella",    "name": "Bella",    "gender": "female", "accent": "American", "grade": "A-"},
    {"id": "af_nicole",   "name": "Nicole",   "gender": "female", "accent": "American", "grade": "B-"},
    {"id": "af_aoede",    "name": "Aoede",    "gender": "female", "accent": "American", "grade": "C+"},
    {"id": "af_kore",     "name": "Kore",     "gender": "female", "accent": "American", "grade": "C+"},
    {"id": "af_sarah",    "name": "Sarah",    "gender": "female", "accent": "American", "grade": "C+"},
    {"id": "af_nova",     "name": "Nova",     "gender": "female", "accent": "American", "grade": "C"},
    {"id": "af_alloy",    "name": "Alloy",    "gender": "female", "accent": "American", "grade": "C"},
    {"id": "af_sky",      "name": "Sky",      "gender": "female", "accent": "American", "grade": "C-"},
    {"id": "af_jessica",  "name": "Jessica",  "gender": "female", "accent": "American", "grade": "D"},
    {"id": "af_river",    "name": "River",    "gender": "female", "accent": "American", "grade": "D"},
    # American male
    {"id": "am_michael",  "name": "Michael",  "gender": "male",   "accent": "American", "grade": "C+"},
    {"id": "am_fenrir",   "name": "Fenrir",   "gender": "male",   "accent": "American", "grade": "C+"},
    {"id": "am_puck",     "name": "Puck",     "gender": "male",   "accent": "American", "grade": "C+"},
    {"id": "am_echo",     "name": "Echo",     "gender": "male",   "accent": "American", "grade": "D"},
    {"id": "am_eric",     "name": "Eric",     "gender": "male",   "accent": "American", "grade": "D"},
    {"id": "am_liam",     "name": "Liam",     "gender": "male",   "accent": "American", "grade": "D"},
    {"id": "am_onyx",     "name": "Onyx",     "gender": "male",   "accent": "American", "grade": "D"},
    {"id": "am_santa",    "name": "Santa",    "gender": "male",   "accent": "American", "grade": "D-"},
    {"id": "am_adam",     "name": "Adam",     "gender": "male",   "accent": "American", "grade": "F+"},
    # British female
    {"id": "bf_emma",     "name": "Emma",     "gender": "female", "accent": "British",  "grade": "B-"},
    {"id": "bf_isabella", "name": "Isabella", "gender": "female", "accent": "British",  "grade": "C"},
    {"id": "bf_alice",    "name": "Alice",    "gender": "female", "accent": "British",  "grade": "D"},
    {"id": "bf_lily",     "name": "Lily",     "gender": "female", "accent": "British",  "grade": "D"},
    # British male
    {"id": "bm_fable",    "name": "Fable",    "gender": "male",   "accent": "British",  "grade": "C"},
    {"id": "bm_george",   "name": "George",   "gender": "male",   "accent": "British",  "grade": "C"},
    {"id": "bm_lewis",    "name": "Lewis",    "gender": "male",   "accent": "British",  "grade": "D+"},
    {"id": "bm_daniel",   "name": "Daniel",   "gender": "male",   "accent": "British",  "grade": "D"},
]


# Custom blended voices — weighted mix of the base voices above. The worker
# resolves these into a tensor at conversion time. Empty for now: a naive
# weighted sum of Kokoro style tensors sounded much worse than abogen's
# blending, so we're not exposing blends until the mix logic is revisited.
CUSTOM_VOICES = []

# Public catalogue = built-in + blends (blends hide the raw blend spec).
VOICES = VOICES + [
    {k: v for k, v in cv.items() if k in ("id", "name", "gender", "accent", "grade")}
    for cv in CUSTOM_VOICES
]

VOICE_IDS = {v["id"] for v in VOICES}
CUSTOM_VOICE_MAP = {cv["id"]: cv for cv in CUSTOM_VOICES}
