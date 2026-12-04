# -*- coding: utf-8 -*-
"""
Laurimate - Campus Assistant Robot
SoftBank Pepper | NAOqi | Python 2.7

Runs 100% on Pepper: only the robot + its internet connection are needed
(no laptop). Launched at every power-on by start_on_boot.py (autoload.ini).

Features:
  1. 4-microphone listening with echo-aware instant barge-in:
       - Pepper's own voice never cuts its answer off
       - a person talking to Pepper interrupts it immediately
       - short listening gaps between sentences catch normal-volume voices
  2. Google Cloud Speech-to-Text (English & Finnish)
  3. Conversational AI (Groq / Gemini / Firebase fallback) that uses
     campus.json as its knowledge and answers in natural spoken language
  4. Sound localization: head and body turn toward the person speaking
  5. Voice commands: turn around / left / right, spin, face me, dance,
     wave, bow, stop / leave it, kids mode
"""

import sys
import os
import time
import json
import base64
import urllib2
import threading
import random
import re
import collections
import audioop
import wave
import StringIO
import Queue
import subprocess
import math
import array
import urllib

for _p in ["/opt/aldebaran/lib/python2.7/site-packages", "/usr/lib/python2.7/site-packages"]:
    if os.path.exists(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

from naoqi import ALProxy, ALModule, ALBroker

# ------------------------------------------------------------------
# Python 2 Unicode Safety
# ------------------------------------------------------------------
try:
    string_types = (str, unicode)
except NameError:
    string_types = (str,)

def to_utf8(val):
    if val is None:
        return ""
    if isinstance(val, unicode):
        return val.encode("utf-8")
    return str(val)

def _to_unicode(val):
    if val is None:
        return u""
    if isinstance(val, unicode):
        return val
    return str(val).decode("utf-8", "ignore")

# ------------------------------------------------------------------
# Configuration
# ------------------------------------------------------------------
PEPPER_IP         = "127.0.0.1" if os.path.exists("/home/nao") else "192.168.0.118"
PEPPER_PORT       = 9559
LAURIMATE_DIR     = os.path.dirname(os.path.abspath(__file__))
KIDS_FLAG         = "/tmp/laurimate_kids_webview_v6.flag"
TABLET_URL_BASE   = "http://198.18.0.1/apps/laurimate-1e47c7/index.html"
FIREBASE_URL      = "https://chatwithgemini-wfqmz3bdja-uc.a.run.app"

# ------------------------------------------------------------------
# API keys live ON THE ROBOT (never in git):
#   /home/nao/Laurimate/api_keys.json   {"groq_api_key": "...", "gemini_api_key": "..."}
#   or /home/nao/Laurimate/groq_key.txt and /home/nao/Laurimate/gemini_key.txt
#   or environment variables GROQ_API_KEY / GEMINI_API_KEY
# ------------------------------------------------------------------
_KEY_DIRS = [LAURIMATE_DIR, "/home/nao/Laurimate", os.getcwd()]


def _load_api_config():
    for d in _KEY_DIRS:
        p = os.path.join(d, "api_keys.json")
        if os.path.exists(p):
            try:
                with open(p, "r") as f:
                    cfg = json.load(f)
                if isinstance(cfg, dict):
                    return cfg
            except Exception as e:
                print("[Laurimate] api_keys.json read note: {}".format(e))
    return {}


API_CONFIG = _load_api_config()


def _load_key(cfg_name, env_name, txt_name):
    val = os.environ.get(env_name, "").strip()
    if val:
        return val
    val = to_utf8(API_CONFIG.get(cfg_name, "")).strip()
    if val:
        return val
    for d in _KEY_DIRS:
        p = os.path.join(d, txt_name)
        if os.path.exists(p):
            try:
                with open(p, "r") as f:
                    k = f.read().strip()
                if k:
                    return k
            except Exception:
                pass
    return ""


GROQ_API_KEY      = _load_key("groq_api_key", "GROQ_API_KEY", "groq_key.txt")
GEMINI_API_KEY    = _load_key("gemini_api_key", "GEMINI_API_KEY", "gemini_key.txt")
GOOGLE_STT_KEY    = _load_key("google_stt_key", "GOOGLE_STT_KEY", "google_stt_key.txt") or "AIzaSyBf23uxEGc9upLpirqrdtnfUPKD5um5sDY"

# Fast, natural chat models (first one that works is used)
GROQ_MODELS       = API_CONFIG.get("groq_models") or ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
GROQ_MODEL        = GROQ_MODELS[0]
_GEMINI_SINGLE    = to_utf8(API_CONFIG.get("gemini_model") or "").strip()
GEMINI_MODELS     = API_CONFIG.get("gemini_models") or ([_GEMINI_SINGLE] if _GEMINI_SINGLE else ["gemini-3.5-flash-lite", "gemini-2.5-flash"])
GEMINI_MODEL      = GEMINI_MODELS[0]
AI_PROVIDER_ORDER = API_CONFIG.get("provider_order") or ["groq", "gemini", "firebase"]

# ------------------------------------------------------------------
# Audio / listening
# ------------------------------------------------------------------
SAMPLE_RATE         = 16000     # Rate of the audio sent to Google STT
USE_MULTICHANNEL    = bool(API_CONFIG.get("use_multichannel", True))
MULTI_RATE          = 48000     # NAOqi delivers all 4 head mics only at 48 kHz
MONO_CHANNEL_ENUM   = 3         # Fallback: front microphone only (16 kHz)
STT_CHANNEL_INDEX   = 2         # Interleaved order: Left, Right, Front, Rear -> Front
PREROLL_SECONDS     = 1.0       # Audio kept from before the speech trigger (first word never lost)
START_THRESHOLD_S   = 0.16      # Speech must sustain 160 ms to start listening
SILENCE_TIMEOUT_S   = 1.25      # Silence that ends a question
MIN_SPEECH_SEC      = 0.45      # Ignore short noise bursts
MIN_BARGE_SPEECH_S  = 0.20      # Shorter minimum for interruptions ("stop!")
MAX_RECORD_SEC      = 16.0      # Safety cutoff for long questions
IDLE_SESSION_SEC    = 60.0      # Return to welcome screen after 60 s inactivity
TTS_VOLUME          = 0.72

# Barge-in (interrupting Pepper while it speaks)
#  - Pepper learns the loudness (and 4-mic "fingerprint") of its OWN voice while speaking.
#  - It only stops when a voice is clearly louder than its own voice, or when the
#    4-mic fingerprint shows the sound comes from outside (a person), sustained.
#  - Between sentences Pepper pauses briefly and listens at normal sensitivity.
BARGE_IN_SUSTAIN_S   = 0.30     # Sustained voice needed to interrupt
BARGE_IN_MIN_RMS     = 8800.0   # Absolute floor (measured from Pepper's head mic logs)
BARGE_ENERGY_MARGIN  = 1.25     # x loudest learned TTS echo
BARGE_SIG_MIN_DIST   = 0.20     # Minimum 4-mic fingerprint difference from Pepper's own voice
BARGE_WARMUP_S       = 0.25     # After TTS audio starts, only learn (no interrupt)
GAP_LISTEN_S         = 0.16     # Listening pause between spoken sentences
GAP_CONFIRM_MAX_S    = 0.65     # Extend the pause while a voice is starting
GAP_TAIL_IGNORE_S    = 0.08     # Ignore TTS reverberation tail at the start of a pause

# Sound localization (turn toward the person speaking)
TRACK_MIN_CONFIDENCE = 0.45
TRACK_HEAD_DEADBAND  = 0.10     # rad; motors stay still once aligned
TRACK_BODY_TURN_RAD  = 0.42     # rad (~29 deg); beyond this the whole body turns
TRACK_BODY_COOLDOWN  = 2.5      # s between body turns
HEAD_NEUTRAL_PITCH   = -0.18    # slightly up, toward a standing person's face

# ------------------------------------------------------------------
# Natural Hand Signs & Gestures Library (Categorized by Meaning)
# ------------------------------------------------------------------
GESTURE_HEY = [
    "animations/Stand/Gestures/Hey_1", "animations/Stand/Gestures/Hey_3",
    "animations/Stand/Gestures/Hey_4", "animations/Stand/Gestures/Hey_6"
]
GESTURE_WAVE = [
    "animations/Stand/Gestures/Hey_3", "animations/Stand/Gestures/Hey_1"
]
GESTURE_BYE = [
    "animations/Stand/Gestures/Hey_2", "animations/Stand/Gestures/BowShort_1",
    "animations/Stand/Gestures/Salute_1"
]
GESTURE_ME = [
    "animations/Stand/Gestures/Me_1", "animations/Stand/Gestures/Me_2",
    "animations/Stand/Gestures/Me_4", "animations/Stand/Gestures/Me_7"
]
GESTURE_YOU = [
    "animations/Stand/Gestures/You_1", "animations/Stand/Gestures/You_2",
    "animations/Stand/Gestures/You_3", "animations/Stand/Gestures/You_4",
    "animations/Stand/Gestures/Give_1", "animations/Stand/Gestures/Give_3",
    "animations/Stand/Gestures/Please_1"
]
GESTURE_YES = [
    "animations/Stand/Gestures/Yes_1", "animations/Stand/Gestures/Yes_2",
    "animations/Stand/Gestures/Yes_3", "animations/Stand/Gestures/Great_1"
]
GESTURE_NO = [
    "animations/Stand/Gestures/No_1", "animations/Stand/Gestures/No_2",
    "animations/Stand/Gestures/No_3", "animations/Stand/Gestures/No_8"
]
GESTURE_DONT_KNOW = [
    "animations/Stand/Gestures/IDontKnow_1", "animations/Stand/Gestures/IDontKnow_2",
    "animations/Stand/Gestures/IDontKnow_3", "animations/Stand/Gestures/Maybe_1"
]
GESTURE_DIRECTION = [
    "animations/Stand/Gestures/ShowFloor_1", "animations/Stand/Gestures/ShowFloor_2",
    "animations/Stand/Gestures/ShowFloor_3", "animations/Stand/Gestures/Far_1",
    "animations/Stand/Gestures/Far_2", "animations/Stand/Gestures/TakePlace_1",
    "animations/Stand/Gestures/TakePlace_2", "animations/Stand/Gestures/Look_1"
]
GESTURE_SKY_WEATHER = [
    "animations/Stand/Gestures/ShowSky_1", "animations/Stand/Gestures/ShowSky_2",
    "animations/Stand/Gestures/ShowSky_4", "animations/Stand/Gestures/ShowSky_6",
    "animations/Stand/Gestures/ShowSky_8"
]
GESTURE_SHOW = [
    "animations/Stand/Gestures/ShowTablet_1", "animations/Stand/Gestures/ShowTablet_2",
    "animations/Stand/Gestures/ShowTablet_3", "animations/Stand/Gestures/This_1",
    "animations/Stand/Gestures/This_2", "animations/Stand/Gestures/This_3"
]
GESTURE_FOOD = [
    "animations/Stand/Gestures/Yum_1", "animations/Stand/Gestures/Give_4",
    "animations/Stand/Gestures/Everything_1", "animations/Stand/Gestures/Enthusiastic_4"
]
GESTURE_COUNT_ALL = [
    "animations/Stand/Gestures/Everything_1", "animations/Stand/Gestures/Everything_2",
    "animations/Stand/Gestures/Everything_3", "animations/Stand/Gestures/Everything_4",
    "animations/Stand/Gestures/CountTwo_1", "animations/Stand/Gestures/CountThree_1",
    "animations/Stand/Gestures/Choice_1"
]
GESTURE_ENTHUSE = [
    "animations/Stand/Gestures/Enthusiastic_4", "animations/Stand/Gestures/Enthusiastic_5",
    "animations/Stand/Gestures/Joy_1", "animations/Stand/Gestures/Excited_1",
    "animations/Stand/Gestures/Great_1"
]
GESTURE_STORY = [
    "animations/Stand/Gestures/YouKnowWhat_1", "animations/Stand/Gestures/YouKnowWhat_2",
    "animations/Stand/Gestures/YouKnowWhat_3", "animations/Stand/Gestures/YouKnowWhat_5",
    "animations/Stand/Gestures/WhatSThis_1", "animations/Stand/Gestures/WhatSThis_2",
    "animations/Stand/Gestures/This_4", "animations/Stand/Gestures/This_5"
]
GESTURE_EXPLAIN = [
    "animations/Stand/Gestures/Explain_1", "animations/Stand/Gestures/Explain_2",
    "animations/Stand/Gestures/Explain_3", "animations/Stand/Gestures/Explain_4",
    "animations/Stand/Gestures/Explain_5", "animations/Stand/Gestures/Explain_6",
    "animations/Stand/Gestures/Explain_7", "animations/Stand/Gestures/Explain_8",
    "animations/Stand/Gestures/Explain_10", "animations/Stand/Gestures/Explain_11",
    "animations/Stand/BodyTalk/Speaking/BodyTalk_1", "animations/Stand/BodyTalk/Speaking/BodyTalk_2",
    "animations/Stand/BodyTalk/Speaking/BodyTalk_3", "animations/Stand/BodyTalk/Speaking/BodyTalk_4",
    "animations/Stand/BodyTalk/Speaking/BodyTalk_5", "animations/Stand/BodyTalk/Speaking/BodyTalk_6"
]
GESTURE_THINKING = [
    "animations/Stand/Gestures/Thinking_1", "animations/Stand/Gestures/Thinking_3",
    "animations/Stand/Gestures/Thinking_4", "animations/Stand/Gestures/Thinking_6"
]

INSTANT_CACHE = {
    "hello":             "Hello! I am Laurimate, your campus assistant. How can I help you today?",
    "hi":                "Hi there! How can I help you?",
    "hey":               "Hey! What would you like to know about Laurea?",
    "hey laurimate":     "Hello! I am here and listening.",
    "moi":               "Moi! Kuinka voin auttaa sinua tänään?",
    "moikka":            "Moikka! Miten voin auttaa sinua?",
    "moro":              "Moro! Mitä haluaisit tietää Laureasta?",
    "hei":               "Hei! Mitä haluaisit tietää Laureasta?",
    "heippa":            "Heippa! Kuinka voin auttaa?",
    "terve":             "Terve! Kuinka voin auttaa?",
    "huomenta":          "Hyvää huomenta! Kuinka voin auttaa sinua tänään?",
    "hyvää huomenta":    "Hyvää huomenta! Miten voin auttaa?",
    "päivää":            "Hyvää päivää! Kuinka voin auttaa?",
    "hyvää päivää":      "Hyvää päivää! Kuinka voin auttaa sinua Laureassa?",
    "mitä kuuluu":       "Kiitos, minulle kuuluu oikein hyvää! Entä sinulle, miten voin auttaa?",
    "kuka sinä olet":    "Olen Laurimate, Laurean älykäs kampusrobotti. Rakesh ja Prasiddha ovat luoneet minut.",
    "kuka olet":         "Olen Laurimate, Laurean kampusavustajarobotti.",
    "puhutko suomea":    "Kyllä, puhun suomea ja englantia! Kysy vain mitä tahansa.",
    "thank you":         "You are warmly welcome!",
    "thanks":            "Happy to help!",
    "kiitos":            "Ole hyvä! Autan mielelläni.",
    "kiitti":            "Ole hyvä!",
    "kiitoksia":         "Ole hyvä! Mukava olla avuksi.",
    "paljon kiitoksia":  "Ole hyvä! Mukavaa päivää sinulle.",
    "anteeksi":          "Ei mitään! Kuinka voin auttaa sinua?",
    "bye":               "Goodbye! Have a wonderful day at Laurea!",
    "goodbye":           "Goodbye! See you soon!",
    "näkemiin":          "Näkemiin! Hyvää päivänjatkoa Laureassa!",
    "nähdään":           "Nähdään taas! Mukavaa päivää!",
    "hei hei":           "Hei hei! Nähdään taas!"
}

STOP_WORDS = set([
    "what", "where", "when", "how", "who", "whom", "whose", "which", "why",
    "is", "are", "was", "were", "be", "been", "being", "am",
    "the", "a", "an", "to", "from", "in", "on", "at", "of", "for", "with", "without", "by", "about", "into", "onto",
    "can", "could", "would", "should", "will", "shall", "may", "might", "must",
    "i", "you", "he", "she", "it", "we", "they", "me", "him", "her", "us", "them", "my", "your", "our", "their",
    "this", "that", "these", "those", "there", "here",
    "do", "does", "did", "done", "doing", "go", "going", "get", "got", "getting", "make", "making",
    "have", "has", "had", "having", "need", "want", "like", "know", "think", "find", "give",
    "tell", "show", "please", "thanks", "thank", "hey", "hi", "hello", "mate", "uh", "um", "oh", "well", "ok", "okay",
    "right", "now", "today", "currently", "just", "really", "very", "much", "many", "some", "any", "more", "also",
    "far", "away", "long", "big", "small", "good", "bad", "best", "better", "thing", "things",
    "something", "anything", "everything", "someone", "anyone", "explain", "mean", "meaning", "use", "used", "using",
    "simple", "word", "words",
    "laurimate",
    "mitä", "missä", "milloin", "miten", "kuka", "miksi", "onko", "se", "ja", "ole", "on", "voitko", "kerro", "minulle"
])

LaurimateAudioInstance = None


# ==================================================================
# Live Weather & Live Time Services (100% Free, Direct on Pepper)
# ==================================================================

cached_weather_str = ""
last_weather_fetch = 0.0
_last_weather_attempt = 0.0

def get_live_weather():
    """Fetches real-time weather in Leppävaara, Espoo via Open-Meteo (No API key needed)."""
    global cached_weather_str, last_weather_fetch, _last_weather_attempt
    now_ts = time.time()
    # Cache weather for 10 minutes to be fast and gentle on network
    if cached_weather_str and (now_ts - last_weather_fetch) < 600.0:
        return cached_weather_str
    if (now_ts - _last_weather_attempt) < 60.0:
        return cached_weather_str or "currently unavailable"
    _last_weather_attempt = now_ts

    try:
        cmd = ["curl", "-s", "--max-time", "4", "http://api.open-meteo.com/v1/forecast?latitude=60.2185&longitude=24.8126&current_weather=true"]
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, _ = p.communicate()
        data = json.loads(out)
        cw = data.get("current_weather", {})
        temp = cw.get("temperature", "")
        wind = cw.get("windspeed", "")
        code = cw.get("weathercode", 0)

        condition = "clear sky"
        if code in [1, 2, 3]: condition = "partly cloudy"
        elif code in [45, 48]: condition = "foggy"
        elif code in [51, 53, 55, 61, 63, 65]: condition = "rainy"
        elif code in [71, 73, 75, 77, 85, 86]: condition = "snowing"
        elif code in [95, 96, 99]: condition = "thunderstorm"

        weather_desc = "{:.0f} degrees Celsius, {}, wind speed {} km/h".format(float(temp), condition, wind)
        cached_weather_str = weather_desc
        last_weather_fetch = now_ts
        print("[Laurimate] Live weather updated: {}".format(weather_desc))
        return weather_desc
    except Exception as e:
        print("[Laurimate] Weather fetch note: {}".format(e))
        return cached_weather_str or "currently unavailable"


def _helsinki_from_utc(utc):
    """Convert a naive UTC datetime to Helsinki time (EET UTC+2 / EEST UTC+3, EU DST rules)."""
    import datetime
    def last_sunday(year, month):
        d = datetime.datetime(year, month, 31)
        while d.weekday() != 6:
            d -= datetime.timedelta(days=1)
        return d
    start = last_sunday(utc.year, 3).replace(hour=1)    # last Sunday of March, 01:00 UTC
    end = last_sunday(utc.year, 10).replace(hour=1)     # last Sunday of October, 01:00 UTC
    offset = 3 if start <= utc < end else 2
    return utc + datetime.timedelta(hours=offset)


# The robot's own clock is unreliable (it can be years off), so we read real time
# from the internet once, remember how far the robot clock is off, and apply that.
_time_offset = None       # real UTC minus robot clock, in seconds
_time_offset_at = 0.0
_last_time_attempt = 0.0


def _fetch_real_utc():
    """Returns a naive UTC datetime from the internet, or None."""
    import datetime
    import email.utils
    # 1) timeapi.io gives Helsinki time directly (already DST-correct)
    try:
        cmd = ["curl", "-k", "-s", "--max-time", "4",
               "https://timeapi.io/api/Time/current/zone?timeZone=Europe/Helsinki"]
        out, _ = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE).communicate()
        d = json.loads(out)
        hel = datetime.datetime(int(d["year"]), int(d["month"]), int(d["day"]), int(d["hour"]), int(d["minute"]), int(d.get("seconds", 0)))
        hours = 3 if d.get("dstActive") else 2
        return hel - datetime.timedelta(hours=hours)
    except Exception:
        pass
    # 2) HTTP Date header (always UTC) from a reliable server
    for url in ["http://www.google.com", "http://www.cloudflare.com"]:
        try:
            out, _ = subprocess.Popen(["curl", "-s", "-I", "--max-time", "4", url],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE).communicate()
            m = re.search(r"^Date:\s*(.+?)\s*$", out, re.I | re.M)
            if m:
                tup = email.utils.parsedate(m.group(1))
                return datetime.datetime(*tup[:6])
        except Exception:
            pass
    return None


def _helsinki_now():
    """Current Helsinki time, independent of the robot's (wrong) clock when internet is available."""
    import datetime
    global _time_offset, _time_offset_at, _last_time_attempt
    now_ts = time.time()
    if (_time_offset is None or (now_ts - _time_offset_at) > 600) and (now_ts - _last_time_attempt) > 60:
        _last_time_attempt = now_ts
        real_utc = _fetch_real_utc()
        if real_utc is not None:
            robot_utc = datetime.datetime.utcfromtimestamp(now_ts)
            _time_offset = (real_utc - robot_utc).total_seconds()
            _time_offset_at = now_ts
            print("[Laurimate] Clock synced from internet (robot clock off by {:.0f}s)".format(_time_offset))
    utc = datetime.datetime.utcfromtimestamp(now_ts)
    if _time_offset is not None:
        utc += datetime.timedelta(seconds=_time_offset)
    return _helsinki_from_utc(utc)


def get_live_time_str(lang="en"):
    """Returns Helsinki day, time and date."""
    now = _helsinki_now()
    wd = now.weekday()  # Monday = 0
    if lang == "fi":
        days_fi = ["maanantai", "tiistai", "keskiviikko", "torstai", "perjantai", "lauantai", "sunnuntai"]
        return "{}, kello on {:02d}:{:02d}, {}.{}.{}".format(days_fi[wd], now.hour, now.minute, now.day, now.month, now.year)
    days_en = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    return "{}, {:02d}:{:02d}, {}/{}/{}".format(days_en[wd], now.hour, now.minute, now.month, now.day, now.year)


# ==================================================================
# Local Campus Knowledge Base (1,650 Questions & Answers)
# ==================================================================

CORE_CAMPUS_FACTS = (
    u"LAUREA LEPPÄVAARA CAMPUS ESSENTIAL FACTS:\n"
    u"- Address: Vanha maantie 9, 02650 Espoo, Finland.\n"
    u"- Getting there: Leppävaara train station is about a 7-8 min walk (~600m). Located in HSL B zone.\n"
    u"- Entrances: Main entrance on 1st floor; Stairway B entrance on ground floor (has elevator).\n"
    u"- Reception & Lobby Services: 1st floor at main entrance. Phone: +358 9 8868 7402, email: aulapalvelut.leppavaara@laurea.fi.\n"
    u"- Opening hours: Open weekdays during daytime. Closed on weekends.\n"
    u"- Wi-Fi: The Wi-Fi SSID is the 'eduroam' network, and students/staff log in using their Laurea student email (username@laurea.fi) and password. Visitors can use 'Laurea-Guest'.\n"
    u"- Canteen / Student Lunch: Campus restaurant BarLaurea / cafeteria on ground floor. Discounted student lunch with student card; menus are in the Tuudo app.\n"
    u"- Library: Laurea Leppävaara Library on campus. Books, quiet study spaces, computers, group work rooms. Library card in Tuudo app.\n"
    u"- Printing & Copying: Multifunctional printers across campus. Log in using student card or Laurea credentials.\n"
    u"- Student Services / Study Affairs: Assists with enrollment, study certificates, transcript of records (Pakki at pakki.laurea.fi).\n"
    u"- Campuses: Leppävaara (Espoo), Otaniemi, Tikkurila (Vantaa), Hyvinkää, Porvoo, and Lohja."
)

CAMPUS_SYNONYMS = {
    "wifi": ["wifi", "eduroam", "wireless", "network"],
    "internet": ["wifi", "eduroam", "network"],
    "password": ["password", "eduroam", "credentials", "login"],
    "salasana": ["password", "eduroam", "credentials", "login"],
    "verkko": ["wifi", "eduroam", "wireless", "network"],
    "toilet": ["restroom", "toilet", "accessible"],
    "bathroom": ["restroom", "toilet", "accessible"],
    "wc": ["restroom", "toilet"],
    "vessa": ["restroom", "toilet", "accessible"],
    "canteen": ["restaurant", "lunch", "cafeteria", "menu", "tuudo"],
    "cafeteria": ["restaurant", "lunch", "cafeteria", "menu", "tuudo"],
    "food": ["restaurant", "lunch", "menu", "cafe", "tuudo"],
    "coffee": ["cafe", "cafeteria", "restaurant", "lunch", "kahvila"],
    "kahvi": ["cafe", "cafeteria", "restaurant", "lunch"],
    "schedule": ["timetable", "schedule", "tuudo", "pakki"],
    "exam": ["exam", "tentti", "retake", "grade"],
    "eat": ["restaurant", "lunch", "menu"],
    "ruokala": ["restaurant", "lunch", "cafeteria", "menu", "tuudo"],
    "ravintola": ["restaurant", "lunch", "cafeteria", "menu", "tuudo"],
    "ruoka": ["restaurant", "lunch", "menu", "tuudo"],
    "ruokalista": ["restaurant", "lunch", "menu", "tuudo"],
    "lounas": ["restaurant", "lunch", "menu", "tuudo"],
    "kahvila": ["cafe", "cafeteria", "restaurant", "lunch"],
    "kirjasto": ["library", "libleppavaara"],
    "opintotoimisto": ["student", "services", "office", "study", "affairs", "pakki"],
    "aulapalvelut": ["reception", "lobby", "entrance", "services"],
    "lukujärjestys": ["timetable", "schedule", "tuudo", "pakki"],
    "lukujarjestys": ["timetable", "schedule", "tuudo", "pakki"],
    "opiskelijakortti": ["student", "card", "tuudo", "discount", "lunch"],
    "pysäköinti": ["parking", "car", "park", "permit"],
    "pysakointi": ["parking", "car", "park", "permit"],
    "osoite": ["address", "vanha", "maantie", "location", "espoo"],
    "aukioloajat": ["opening", "hours", "open", "close", "door"],
    "juna": ["train", "station", "leppavaara", "walk", "hsl"],
    "train": ["station", "leppavaara", "walk", "hsl"],
    "bussi": ["buses", "hsl", "terminal", "station"],
    "bus": ["buses", "hsl", "terminal", "station"],
    "leppävaara": ["leppavaara", "vanha", "maantie", "espoo", "campus", "station"],
    "leppavaara": ["leppavaara", "vanha", "maantie", "espoo", "campus", "station"],
    "tikkurila": ["tikkurila", "vantaa", "campus", "ratatie"],
    "otaniemi": ["otaniemi", "espoo", "campus", "metsanpojankuja"],
    "hyvinkää": ["hyvinkaa", "campus", "udenmaankatu"],
    "hyvinkaa": ["hyvinkaa", "campus", "udenmaankatu"],
    "porvoo": ["porvoo", "campus", "taidetehtaankatu"],
    "lohja": ["lohja", "campus", "nummenkatu"],
}


def _normalize_for_search(text):
    """Collapses hyphenated words like 'Wi-Fi' -> 'wifi' so spoken 'wifi' matches 'Wi-Fi' in campus.json."""
    t = text.lower()
    t = re.sub(r'(\w)-(\w)', r'\1\2', t)
    return t


def _word_stem(w):
    w = w.lower()
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 4 and w.endswith("es"):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


class CampusDatabase(object):
    def __init__(self, json_path="/home/nao/Laurimate/campus.json"):
        self.faqs = []       # list of (q, a, q_stems, a_norm)
        base_dir = os.path.dirname(os.path.abspath(__file__))

        for jp in [json_path, os.path.join(base_dir, "campus.json"), os.path.join(base_dir, "functions", "data", "campus.json")]:
            if os.path.exists(jp):
                try:
                    with open(jp, "r") as f:
                        data = json.load(f)
                    sections = data.get("sections", {})
                    for s_key, sec in sections.items():
                        questions = sec.get("questions", {})
                        for q_key, item in questions.items():
                            q = to_utf8(item.get("q", ""))
                            a = to_utf8(item.get("a", ""))
                            if q and a:
                                q_norm = _normalize_for_search(q)
                                a_norm = _normalize_for_search(a)
                                q_words = [w for w in re.findall(r'\b\w+\b', q_norm) if len(w) >= 2]
                                q_stems = set(_word_stem(w) for w in q_words)
                                self.faqs.append((q, a, q_stems, a_norm))
                    print("[Laurimate] Loaded {} campus Q&As from {}".format(len(self.faqs), jp))
                    break
                except Exception as e:
                    print("[Laurimate] Campus DB load note: {}".format(e))

    def get_context(self, query, top_k=8):
        """Extracts top relevant Q&A facts from campus.json to feed into the AI for natural formatting."""
        if not self.faqs or not query:
            return ""

        q_norm = _normalize_for_search(query)
        raw_words = [
            w for w in re.findall(r'\b\w+\b', q_norm)
            if w not in STOP_WORDS and (len(w) > 2 or w in ("it", "id", "cv", "eu", "vr", "pc", "3d", "ai", "ui", "ux", "wc"))
        ]
        if not raw_words:
            return ""

        expanded = list(raw_words)
        for w in raw_words:
            if w in CAMPUS_SYNONYMS:
                expanded.extend(CAMPUS_SYNONYMS[w])
            stem = _word_stem(w)
            if stem in CAMPUS_SYNONYMS:
                expanded.extend(CAMPUS_SYNONYMS[stem])

        stems = set(_word_stem(w) for w in expanded)
        primary_stems = set(_word_stem(w) for w in raw_words)

        scored = []
        for q, a, q_stems, a_norm in self.faqs:
            score = 0
            primary_overlap = primary_stems.intersection(q_stems)
            syn_overlap = (stems - primary_stems).intersection(q_stems)
            score += len(primary_overlap) * 8 + len(syn_overlap) * 5

            for w in set(expanded):
                if len(w) >= 3 and re.search(r'\b' + re.escape(w), a_norm):
                    score += 3 if w in raw_words else 2

            if score >= 8:
                scored.append((score, q, a))

        if not scored:
            return ""

        scored.sort(key=lambda x: (x[0], -len(x[1])), reverse=True)
        top = scored[:top_k]

        context_lines = []
        for s, q, a in top:
            context_lines.append("Q: {} | A: {}".format(q, a))
        print("[Laurimate] campus.json matched {} facts (top score={}): {}".format(len(top), top[0][0], top[0][1]))
        return "\n".join(context_lines)

    def get_best_match(self, query):
        if not self.faqs or not query:
            return None, 0
        q_norm = _normalize_for_search(query)
        raw_words = [w for w in re.findall(r'\b\w+\b', q_norm) if w not in STOP_WORDS and len(w) > 2]
        if not raw_words:
            return None, 0
        stems = set(_word_stem(w) for w in raw_words)
        best_match = None
        best_score = 0
        for q, a, q_stems, a_norm in self.faqs:
            score = len(stems.intersection(q_stems)) * 8
            if score > best_score:
                best_score = score
                best_match = (q, a)
        if best_score >= 8:
            return best_match, best_score
        return None, 0

campus_db = CampusDatabase()


# ==================================================================
# Live Website & Web Search (100% Free, Direct on Pepper)
# ==================================================================

def _curl_text(url, timeout=4):
    try:
        cmd = ["curl", "-k", "-s", "-L", "--max-time", str(timeout), "-A", "Mozilla/5.0 (Laurimate Pepper)", url]
        out, _ = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE).communicate()
        return out
    except Exception:
        return ""


def _page_excerpt(url, query_words, max_chars=900):
    """Downloads a web page and returns the paragraphs most relevant to the question."""
    raw = _curl_text(url, 4)
    if not raw:
        return ""
    html = raw.decode("utf-8", "ignore")
    html = re.sub(r'(?is)<(script|style|nav|header|footer|noscript)[^>]*>.*?</\1>', ' ', html)
    paras = re.findall(r'(?is)<(?:p|li|h2|h3)[^>]*>(.*?)</(?:p|li|h2|h3)>', html)
    cleaned = []
    for ptxt in paras:
        ptxt = re.sub(r'(?s)<[^>]+>', ' ', ptxt)
        ptxt = re.sub(r'&(#8217|#8216|rsquo|lsquo);', "'", ptxt)
        ptxt = re.sub(r'&(#8211|#8212|ndash|mdash);', '-', ptxt)
        ptxt = re.sub(r'&nbsp;', ' ', ptxt)
        ptxt = re.sub(r'&amp;', '&', ptxt)
        ptxt = re.sub(r'\s+', ' ', ptxt).strip()
        if len(ptxt) > 40:
            cleaned.append(ptxt)
    if not cleaned:
        return ""
    def rel(ptxt):
        low = ptxt.lower()
        return sum(1 for w in query_words if w in low)
    ranked = [c for c in sorted(cleaned, key=rel, reverse=True) if rel(c) > 0]
    text = " ".join(ranked[:4])
    return to_utf8(text[:max_chars])


def search_laurea_website(query):
    """Searches the official laurea.fi site and returns real page text (not just titles)."""
    try:
        words = [w.lower() for w in re.findall(r'\w+', query) if w.lower() not in STOP_WORDS and len(w) > 2]
        clean_q = re.sub(r'[^\w\s]', '', query).strip()
        if not clean_q or not words:
            return ""
        out = _curl_text("https://www.laurea.fi/wp-json/wp/v2/search?search=" + urllib.quote_plus(to_utf8(clean_q)) + "&per_page=3", 4)
        data = json.loads(out)
        if not isinstance(data, list) or not data:
            return ""
        results = []
        for item in data[:2]:
            title = to_utf8(item.get("title", ""))
            url = to_utf8(item.get("url", ""))
            if not url:
                continue
            excerpt = _page_excerpt(url, words)
            if excerpt:
                results.append("[laurea.fi: {}] {}".format(title, excerpt))
        if results:
            print("[Laurimate] Found {} relevant pages on laurea.fi".format(len(results)))
        return "\n".join(results)
    except Exception as e:
        print("[Laurimate] Laurea.fi search note: {}".format(e))
    return ""


def search_wikipedia(query):
    """Short verified encyclopedia extracts (top 3 pages) for general-knowledge questions."""
    try:
        clean_q = re.sub(r'[^\w\s]', '', query).strip()
        if not clean_q:
            return ""
        url = ("https://en.wikipedia.org/w/api.php?action=query&generator=search&gsrlimit=3&prop=extracts"
               "&exintro=1&explaintext=1&exsentences=4&format=json&gsrsearch=" + urllib.quote_plus(to_utf8(clean_q)))
        data = json.loads(_curl_text(url, 4))
        pages = data.get("query", {}).get("pages", {})
        out_list = []
        for pg in sorted(pages.values(), key=lambda x: x.get("index", 99)):
            extract = to_utf8(pg.get("extract", "")).strip()
            if extract:
                title = to_utf8(pg.get("title", ""))
                print("[Laurimate] Found Wikipedia extract: {}".format(title))
                out_list.append("[Wikipedia: {}] {}".format(title, extract[:500]))
        return "\n".join(out_list)
    except Exception as e:
        print("[Laurimate] Wikipedia note: {}".format(e))
    return ""


def search_web_instant(query):
    """DuckDuckGo Instant Answer (free, no key)."""
    try:
        clean_q = re.sub(r'[^\w\s]', '', query).strip()
        if not clean_q:
            return ""
        data = json.loads(_curl_text("https://api.duckduckgo.com/?q=" + urllib.quote_plus(to_utf8(clean_q)) + "&format=json", 4))
        abstract = to_utf8(data.get("AbstractText", "")).strip()
        if abstract:
            return "[Web: {}] {}".format(to_utf8(data.get("AbstractSource", "Web")), abstract[:700])
    except Exception as e:
        print("[Laurimate] Web search note: {}".format(e))
    return ""


def gather_web_sources(question):
    """Runs laurea.fi, Wikipedia and DuckDuckGo lookups in parallel; returns list of source strings."""
    results = {}
    def run(name, fn):
        try:
            results[name] = fn(question)
        except Exception:
            results[name] = ""
    threads = []
    for name, fn in [("laurea", search_laurea_website), ("wiki", search_wikipedia), ("ddg", search_web_instant)]:
        th = threading.Thread(target=run, args=(name, fn))
        th.daemon = True
        th.start()
        threads.append(th)
    deadline = time.time() + 7.0
    for th in threads:
        th.join(max(0.1, deadline - time.time()))
    return [results[k] for k in ("laurea", "wiki", "ddg") if results.get(k)]


# ==================================================================
# Tablet UI Helpers
# ==================================================================

def _ensure_webview_layer_on_top(tablet):
    """Brings the loaded WebView layer to the foreground without reloading the page."""
    if tablet and not os.path.exists("/tmp/laurimate_kids_webview_v6.flag"):
        try: tablet.showWebview()
        except Exception: pass

def set_welcome(tablet):
    if tablet:
        _ensure_webview_layer_on_top(tablet)
        try: tablet.executeJS("showWelcome();")
        except Exception: pass

def set_listening(tablet):
    if tablet:
        _ensure_webview_layer_on_top(tablet)
        try: tablet.executeJS("showListening();")
        except Exception: pass

def set_thinking(tablet):
    if tablet:
        _ensure_webview_layer_on_top(tablet)
        try: tablet.executeJS("showThinking();")
        except Exception: pass

def set_transcript(tablet, transcript):
    if tablet and transcript:
        _ensure_webview_layer_on_top(tablet)
        try:
            tablet.executeJS("showTranscript({});".format(json.dumps(_to_unicode(transcript))))
        except Exception: pass

def set_answer(tablet, question, answer, source="ai"):
    if tablet:
        _ensure_webview_layer_on_top(tablet)
        try:
            tablet.executeJS("showAnswer({}, {}, {});".format(
                json.dumps(_to_unicode(question)),
                json.dumps(_to_unicode(answer)),
                json.dumps(to_utf8(source))
            ))
        except Exception: pass

def set_no_speech(tablet):
    if tablet:
        _ensure_webview_layer_on_top(tablet)
        try: tablet.executeJS("showNoSpeech();")
        except Exception: pass

def play_gesture_async(animation_player, gesture_path):
    if not gesture_path: return
    if isinstance(gesture_path, list):
        gesture_path = random.choice(gesture_path)

    def _run():
        try: animation_player.run(gesture_path)
        except Exception as e:
            print("[Laurimate] Gesture error: {}".format(e))
    t = threading.Thread(target=_run)
    t.daemon = True
    t.start()


# ==================================================================
# Finnish Speech Recognition Hints, Samples & Fast Phonetic Normalizer
# ==================================================================

FINNISH_PHRASE_HINTS = [
    # Campuses & phonetic variants
    "Laurea", "Lauria", "Loria", "Laurean", "Laureassa", "Laureasta",
    "Laurimate", "Lauri mate",
    "Leppävaara", "Leppavaara", "Leppavara", "Lepavara", "Leppa vaara",
    "Leppävaaran", "Leppävaarassa", "Leppävaaraan", "Leppavaaran",
    "Tikkurila", "Tikurilla", "Tikkurilla", "Tikurila", "Tiku rila",
    "Tikkurilan", "Tikkurilassa", "Tikkurilaan",
    "Otaniemi", "Ota niemi", "Otaniemen", "Otaniemessä", "Otaniemeen",
    "Hyvinkää", "Hyvinkaa", "Hyvinka", "Huvinka", "Hyvinkään", "Hyvinkäällä",
    "Porvoo", "Porvo", "Porvoon", "Porvoossa",
    "Lohja", "Lohya", "Lohjan", "Lohjalla",
    # Cities, streets & transport
    "Espoo", "Espoon", "Espoossa", "Vantaa", "Vantaan", "Vantaalla",
    "Helsinki", "Helsingin", "Vanha maantie", "Vanha maantie 9", "HSL",
    # Campus systems & student life
    "eduroam", "Tuudo", "Tudo", "Moodle", "Pakki", "Paki",
    "Laureamko", "BarLaurea", "Bar Laurea", "Kela", "HOAS", "AMK",
    # Common Finnish campus nouns
    "kirjasto", "kirjastossa", "ruokala", "ravintola", "ruokalista", "lounas", "kahvila",
    "opintotoimisto", "aulapalvelut", "vessa", "pysäköinti", "lukujärjestys",
    "opiskelija", "opiskelijakortti", "osoite", "aukioloajat", "juna", "bussi",
    # Common Finnish greetings & question starters
    "terve", "päivää", "hyvää päivää", "huomenta", "hyvää huomenta",
    "kiitos", "kiitti", "kiitoksia", "paljon kiitoksia", "ole hyvä",
    "näkemiin", "nähdään", "hei hei", "anteeksi",
    "moi", "moikka", "moro", "hei", "heippa",
    "mitä", "mitä kuuluu", "missä", "missä on", "milloin", "miten",
    "kuka", "kuka olet", "onko", "voitko", "puhutko suomea", "kello", "sää",
    "tanssi", "tanssitaan", "käänny", "käänny ympäri", "käänny vasemmalle",
    "käänny oikealle", "vasemmalle", "oikealle", "lopeta", "odota", "lasten tila"
]

# Direct multi-word & single-word spoken mishearing samples -> Canonical Finnish word
FINNISH_RECOGNITION_SAMPLES = [
    # Leppävaara samples (hardest Finnish word for English STT)
    ("leppa vaara", "Leppävaara"), ("lepa vaara", "Leppävaara"), ("lepa vara", "Leppävaara"),
    ("leppa vara", "Leppävaara"), ("lipa vara", "Leppävaara"), ("lipa vaara", "Leppävaara"),
    ("leppä vaara", "Leppävaara"), ("let the vara", "Leppävaara"), ("leopard vara", "Leppävaara"),
    ("leppa bar", "Leppävaara"), ("lepa bar", "Leppävaara"), ("leppavara", "Leppävaara"),
    ("lepavara", "Leppävaara"), ("lepavaara", "Leppävaara"), ("leppavaara", "Leppävaara"),
    ("leppavaaran", "Leppävaara"), ("leppavarassa", "Leppävaara"), ("leppavaar", "Leppävaara"),

    # Tikkurila samples
    ("tiku rila", "Tikkurila"), ("tiku rilla", "Tikkurila"), ("tikka rilla", "Tikkurila"),
    ("tikka rila", "Tikkurila"), ("tequila campus", "Tikkurila campus"),
    ("tikurilla", "Tikkurila"), ("tikkurilla", "Tikkurila"), ("tikurila", "Tikkurila"),
    ("ticorila", "Tikkurila"), ("tecurila", "Tikkurila"), ("tickrila", "Tikkurila"),
    ("tikorila", "Tikkurila"), ("tikurilan", "Tikkurila"), ("tikkuril", "Tikkurila"),

    # Laurea & Laurimate samples
    ("lauri mate", "Laurimate"), ("laurie mate", "Laurimate"), ("lori mate", "Laurimate"),
    ("laurea mate", "Laurimate"), ("lory mate", "Laurimate"), ("lauramite", "Laurimate"),
    ("bar laura", "BarLaurea"), ("bar loria", "BarLaurea"), ("bar lauria", "BarLaurea"),
    ("bar laurea", "BarLaurea"),
    ("laurea amko", "Laureamko"), ("lauriamko", "Laureamko"), ("lauramko", "Laureamko"),
    ("loriamko", "Laureamko"),
    ("lauria", "Laurea"), ("laura", "Laurea"), ("loria", "Laurea"), ("lorea", "Laurea"),
    ("lorya", "Laurea"), ("gloria campus", "Laurea campus"), ("lowry", "Laurea"),
    ("lauriam", "Laurea"), ("lauream", "Laurea"),

    # Otaniemi, Hyvinkää, Porvoo, Lohja, Vanha maantie
    ("ota niemi", "Otaniemi"), ("otta niemi", "Otaniemi"), ("ota nimi", "Otaniemi"),
    ("otanimi", "Otaniemi"), ("autoniemi", "Otaniemi"), ("atanimi", "Otaniemi"),
    ("hyvinkaa", "Hyvinkää"), ("hyvinka", "Hyvinkää"), ("huvinka", "Hyvinkää"),
    ("huvinkaa", "Hyvinkää"), ("hivinka", "Hyvinkää"), ("hivinkaa", "Hyvinkää"),
    ("hyvinga", "Hyvinkää"), ("hoovinka", "Hyvinkää"), ("heavinka", "Hyvinkää"),
    ("porvo", "Porvoo"), ("poorvo", "Porvoo"), ("poorvoo", "Porvoo"), ("borvo", "Porvoo"),
    ("lohya", "Lohja"), ("loja", "Lohja"), ("loya", "Lohja"),
    ("vanha mantie", "Vanha maantie"), ("vana mantie", "Vanha maantie"),
    ("vanha monty", "Vanha maantie"), ("vanha man tie", "Vanha maantie"),

    # Systems & common Finnish words
    ("edu roam", "eduroam"), ("edu room", "eduroam"), ("eduroom", "eduroam"),
    ("eduram", "eduroam"), ("edurom", "eduroam"),
    ("to do app", "Tuudo"), ("todo app", "Tuudo"), ("two do", "Tuudo"), ("tudo", "Tuudo"),
    ("paki", "Pakki"), ("pucky", "Pakki"), ("packy", "Pakki"),
    ("opinto toimisto", "opintotoimisto"), ("luku järjestys", "lukujärjestys"),
    ("lukujarjestys", "lukujärjestys"), ("pysakointi", "pysäköinti"),
    ("nakemiin", "näkemiin"), ("nahdaan", "nähdään"), ("kito", "kiitos"), ("kitos", "kiitos"),
]

FINNISH_CORRECTIONS = [
    (re.compile(r'\blep+\s*[aäe]?\s*v+[aä]+r+[aä]*(?:n|ssa|ssä|sta|stä|lla|llä|lle|aan|ään)?\b', re.I), "Leppävaara"),
    (re.compile(r'\btik+\s*u?\s*r+\s*[il]+a+(?:n|ssa|sta|lla|lle|an)?\b', re.I), "Tikkurila"),
    (re.compile(r'\b(laura|lauria|loria|lorea|lorya|laurean|laureassa|laureasta|laureaan)\b', re.I), "Laurea"),
    (re.compile(r'\b(h[uy]vink+[aäe]{1,2}(?:n|llä|lla|lle|ltä)?|h[iu]vinka+)\b', re.I), "Hyvinkää"),
    (re.compile(r'\botan\s*[ie]+m+[ie]+(?:n|ssä|ssa|stä|emeen)?\b', re.I), "Otaniemi"),
    (re.compile(r'\bporvo+(?:n|ssa|sta|seen)?\b', re.I), "Porvoo"),
    (re.compile(r'\bloh[jy]a+(?:n|lla|lta|lle)?\b', re.I), "Lohja"),
    (re.compile(r'\bedu\s*ro[aomnu]{2,4}\b', re.I), "eduroam"),
    (re.compile(r'\btu+do+(?:n|ssa|sta)?\b', re.I), "Tuudo"),
    (re.compile(r'\bpak+i(?:n|ssa|sta)?\b', re.I), "Pakki"),
    (re.compile(r'\blaure?a?mko(?:n|ssa)?\b', re.I), "Laureamko"),
]

# Canonical targets for fast phonetic-skeleton fuzzy matching
FINNISH_PHONETIC_TARGETS = [
    ("lepavara",      "Leppävaara"),
    ("lepavaran",     "Leppävaara"),
    ("lepavarasa",    "Leppävaara"),
    ("tikurila",      "Tikkurila"),
    ("tikurilan",     "Tikkurila"),
    ("tikurilasa",    "Tikkurila"),
    ("laurea",        "Laurea"),
    ("laurean",       "Laurea"),
    ("laureasa",      "Laurea"),
    ("laurimate",     "Laurimate"),
    ("otaniemi",      "Otaniemi"),
    ("otaniemen",     "Otaniemi"),
    ("huvinka",       "Hyvinkää"),
    ("huvinkan",      "Hyvinkää"),
    ("porvo",         "Porvoo"),
    ("porvon",        "Porvoo"),
    ("lohja",         "Lohja"),
    ("lohya",         "Lohja"),
    ("laureamko",     "Laureamko"),
    ("barlaurea",     "BarLaurea"),
    ("eduroam",       "eduroam"),
    ("tudo",          "Tuudo"),
    ("paki",          "Pakki"),
    ("kirjasto",      "kirjasto"),
    ("ravintola",     "ravintola"),
    ("ruokala",       "ruokala"),
    ("opintotoimisto","opintotoimisto"),
    ("lukujarjestus", "lukujärjestys"),
    ("opiskelijakorti","opiskelijakortti"),
    ("pusakointi",    "pysäköinti"),
    ("kitos",         "kiitos"),
    ("nakemin",       "näkemiin"),
    ("huomenta",      "huomenta"),
]

FINNISH_ONLY_INDICATORS = set([
    "moi", "moikka", "moro", "hei", "heippa", "terve", "huomenta", "päivää",
    "kiitos", "kiitti", "kiitoksia", "näkemiin", "nähdään", "anteeksi",
    "mitä", "missä", "milloin", "miten", "kuka", "miksi", "mikä", "onko", "voitko",
    "kerro", "minulle", "kuuluu", "kirjasto", "ravintola", "ruokala", "ruokalista",
    "lounas", "kahvila", "opintotoimisto", "lukujärjestys", "opiskelijakortti",
    "pysäköinti", "vessa", "osoite", "aukioloajat", "juna", "bussi", "kello", "sää",
    "tanssi", "tanssitaan", "käänny", "ympäri", "vasemmalle", "oikealle", "lopeta", "odota"
])

ENGLISH_SENTENCE_INDICATORS = set([
    "what", "where", "when", "how", "who", "which", "why", "is", "are", "can", "could",
    "tell", "show", "give", "find", "the", "to", "in", "at", "for", "from", "about", "please"
])


def _phonetic_finnish_skeleton(word):
    """
    Reduces a spoken word to its Finnish phonetic skeleton:
    - Lowercases UTF-8
    - Maps ä->a, ö->o, å->o, y->u, w->v, c->k, q->k
    - Collapses repeated adjacent letters (e.g. 'leppävaara' -> 'lepavara', 'tikurilla' -> 'tikurila')
    """
    if not word:
        return ""
    w = to_utf8(word).lower()
    w = w.replace("\xc3\xa4", "a").replace("\xc3\xb6", "o").replace("\xc3\xa5", "o")
    w = w.replace("\xc3\x84", "a").replace("\xc3\x96", "o").replace("\xc3\x85", "o")
    out = []
    for ch in w:
        if ch == "y": ch = "u"
        elif ch == "w": ch = "v"
        elif ch in ("c", "q"): ch = "k"
        if ch.isalnum():
            if not out or out[-1] != ch:
                out.append(ch)
    return "".join(out)


def _edit_distance_le1(a, b):
    """Fast check whether string a and string b have Levenshtein edit distance <= 1."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        diffs = sum(1 for x, y in zip(a, b) if x != y)
        return diffs <= 1
    if la > lb:
        a, b, la, lb = b, a, lb, la
    # la + 1 == lb
    i = j = diffs = 0
    while i < la and j < lb:
        if a[i] == b[j]:
            i += 1
            j += 1
        else:
            diffs += 1
            if diffs > 1:
                return False
            j += 1
    return True


def _fuzzy_match_finnish_token(token):
    """Snaps an individual word token to a canonical Finnish word if its phonetic skeleton matches."""
    clean = re.sub(r'[^\w\xc3\xa4\xc3\xb6\xc3\xa5\xc3\x84\xc3\x96\xc3\x85]', '', to_utf8(token))
    if len(clean) < 4 or clean.lower() in ENGLISH_SENTENCE_INDICATORS:
        return None
    skel = _phonetic_finnish_skeleton(clean)
    if len(skel) < 4:
        return None
    for target_skel, canonical in FINNISH_PHONETIC_TARGETS:
        if skel == target_skel:
            return canonical
        # Allow 1-character phonetic tolerance on longer Finnish words (e.g. leppavaara, tikkurila, hyvinkää, otaniemi)
        if len(target_skel) >= 6 and len(skel) >= 5 and skel[0] == target_skel[0] and _edit_distance_le1(skel, target_skel):
            return canonical
    return None


def normalize_finnish_words(text):
    """
    3-Stage Fast Finnish Word Normalizer:
      1) Multi-word & known phrase sample replacement (FINNISH_RECOGNITION_SAMPLES)
      2) Regex inflection & phonetic pattern replacement (FINNISH_CORRECTIONS)
      3) Token-level Finnish phonetic skeleton fuzzy matching (FINNISH_PHONETIC_TARGETS)
    """
    if not text:
        return ""
    text = to_utf8(text)

    # Stage 1: Multi-word and exact sample replacements
    for sample, canonical in FINNISH_RECOGNITION_SAMPLES:
        pattern = re.compile(r'\b' + re.escape(sample) + r'\b', re.I)
        text = pattern.sub(canonical, text)

    # Stage 2: Regex pattern replacements
    for pattern, replacement in FINNISH_CORRECTIONS:
        text = pattern.sub(replacement, text)

    # Stage 3: Token-level fuzzy phonetic skeleton snapping
    tokens = text.split()
    out_tokens = []
    for tok in tokens:
        m = re.match(r'^([^\w]*)([\w\xc3\xa4\xc3\xb6\xc3\xa5\xc3\x84\xc3\x96\xc3\x85]+)([^\w]*)$', tok)
        if m:
            prefix, word, suffix = m.group(1), m.group(2), m.group(3)
            matched_canonical = _fuzzy_match_finnish_token(word)
            if matched_canonical:
                out_tokens.append(prefix + matched_canonical + suffix)
                continue
        out_tokens.append(tok)

    return " ".join(out_tokens)


def _score_finnish_alternative(transcript_text):
    """Scores an STT alternative higher if it contains recognized Finnish campus/vocabulary words."""
    norm = normalize_finnish_words(transcript_text)
    words = [w.lower() for w in re.findall(r'[\w\xc3\xa4\xc3\xb6\xc3\xa5]+', norm)]
    bonus = 0
    high_value = set([c.lower() for _, c in FINNISH_PHONETIC_TARGETS]) | FINNISH_ONLY_INDICATORS
    for w in words:
        if w in high_value:
            bonus += 15
    return bonus, norm


def _detect_effective_language(normalized_text, google_lang_code):
    """
    Determines whether the user spoke Finnish ('fi') or English ('en').
    Even if Google STT tags a short Finnish utterance as 'en-US', switches to 'fi'
    when unmistakable Finnish words are present and no English sentence words exist.
    """
    if "fi" in to_utf8(google_lang_code).lower():
        return "fi"
    words = set(re.findall(r'[\w\xc3\xa4\xc3\xb6\xc3\xa5]+', to_utf8(normalized_text).lower()))
    has_fi_words = bool(words.intersection(FINNISH_ONLY_INDICATORS))
    has_en_words = bool(words.intersection(ENGLISH_SENTENCE_INDICATORS))
    if has_fi_words and not has_en_words:
        return "fi"
    return "en"


# ==================================================================
# Speech Recognition & AI Functions
# ==================================================================

def transcribe_audio_google(wav_bytes):
    """
    Transcribe complete utterance using Google Cloud Speech-to-Text.
    Supports English & Finnish simultaneously with heavy phrase biasing (boost=20.0),
    multi-alternative Finnish word scoring, and 3-stage phonetic normalization.
    """
    try:
        url = "https://speech.googleapis.com/v1/speech:recognize?key=" + GOOGLE_STT_KEY
        encoded = base64.b64encode(wav_bytes)
        payload = json.dumps({
            "config": {
                "encoding": "LINEAR16",
                "sampleRateHertz": SAMPLE_RATE,
                "languageCode": "en-US",
                "alternativeLanguageCodes": ["fi-FI"],
                "maxAlternatives": 3,
                "speechContexts": [{
                    "phrases": FINNISH_PHRASE_HINTS,
                    "boost": 20.0
                }]
            },
            "audio": {
                "content": encoded
            }
        })
        req = urllib2.Request(url, data=payload, headers={"Content-Type": "application/json"})
        resp = urllib2.urlopen(req, timeout=10)
        data = json.loads(resp.read())

        results = data.get("results", [])
        if not results:
            return "", "en"

        alternatives = results[0].get("alternatives", [{}])
        raw_transcript = to_utf8(alternatives[0].get("transcript", "")).strip()

        # Pick the best alternative (preferring alternatives that match our Finnish words collection)
        best_norm = normalize_finnish_words(raw_transcript)
        best_score = -1
        for idx, alt in enumerate(alternatives):
            cand_raw = to_utf8(alt.get("transcript", "")).strip()
            if not cand_raw:
                continue
            fi_bonus, cand_norm = _score_finnish_alternative(cand_raw)
            # Rank primary alternative slightly higher unless a secondary alternative caught a Finnish keyword
            total_score = fi_bonus - (idx * 5)
            if total_score > best_score:
                best_score = total_score
                best_norm = cand_norm

        transcript = best_norm
        lang = to_utf8(results[0].get("languageCode", "en-US"))
        lang_short = _detect_effective_language(transcript, lang)

        print("[Laurimate] Transcribed: '{}' (Normalized: '{}', Lang: {})".format(raw_transcript, transcript, lang_short))
        return transcript, lang_short
    except Exception as e:
        print("[Laurimate] STT Error: {}".format(e))
        return "", "en"

# ==================================================================
# AI Answering: natural conversation grounded in campus.json
# (Groq -> Gemini -> Firebase fallback; all called with curl because
#  Pepper's Python 2.7 SSL stack is too old for modern TLS)
# ==================================================================

MAX_ANSWER_WORDS = 70
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GEMINI_URL_TMPL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

try:
    _EMOJI_RE = re.compile(u"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200d]", re.UNICODE)
except re.error:
    _EMOJI_RE = re.compile(u"[\u2600-\u27BF\uFE0F\u200d]", re.UNICODE)


def clean_for_speech(text):
    """Removes markdown, list markers, emojis and NAOqi control characters (^ and \\)."""
    t = _to_unicode(text)
    t = _EMOJI_RE.sub(u"", t)
    t = t.replace(u"\u2018", u"'").replace(u"\u2019", u"'").replace(u"\u201c", u'"').replace(u"\u201d", u'"')
    t = re.sub(u"[\u2010-\u2015]", u"-", t)
    t = t.replace(u"\u00a0", u" ").replace(u"\u202f", u" ")
    t = re.sub(u"\\[([^\\]]+)\\]\\([^)]+\\)", u"\\1", t)
    t = re.sub(u"(?m)^\\s*(?:[-*\u2022]+|\\d+[.)])\\s+", u"", t)
    t = re.sub(u"[*_#`>|~^\\\\]", u"", t)
    t = re.sub(u"\\s+", u" ", t).strip()
    return t.encode("utf-8")


def ensure_complete_sentences(text, max_words=MAX_ANSWER_WORDS):
    """
    Keeps the answer short enough to speak and guarantees it never ends mid-sentence.
    The SAME text is shown on the tablet and spoken, so they always match.
    """
    clean = clean_for_speech(text)
    if not clean:
        return ""
    words = clean.split()
    ends = list(re.finditer(r'[.!?]["\')\]]*(?=\s|$)', clean))
    if not ends:
        if len(words) > max_words:
            clean = " ".join(words[:max_words])
        return clean.rstrip(",;:- ") + "."
    if len(words) <= max_words and clean.rstrip("\"')]")[-1:] in (".", "!", "?"):
        return clean
    best = None
    for m in ends:
        if len(clean[:m.end()].split()) <= max_words + 8:
            best = m.end()
        else:
            break
    if best is None:
        best = ends[0].end()
    return clean[:best].strip()


_provider_cooldown = {}


def _provider_ok(name):
    return time.time() >= _provider_cooldown.get(name, 0.0)


def _provider_fail(name, secs=45.0):
    _provider_cooldown[name] = time.time() + secs


def _curl_post_json(url, payload_obj, headers=None, timeout=12):
    """POST JSON with curl. Returns (parsed_json_or_None, raw_text)."""
    body = json.dumps(payload_obj, ensure_ascii=True)
    cmd = ["curl", "-k", "-s", "--max-time", str(timeout), "-X", "POST", url,
           "-H", "Content-Type: application/json"]
    for h in (headers or []):
        cmd += ["-H", h]
    cmd += ["--data-binary", "@-"]
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, _ = p.communicate(input=body)
    except Exception as e:
        return None, str(e)
    try:
        return json.loads(out), out
    except Exception:
        return None, out or ""


def _call_groq(messages, max_tokens, temperature):
    if not GROQ_API_KEY or not _provider_ok("groq"):
        return ""
    for model in GROQ_MODELS:
        payload = {"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens}
        if "gpt-oss" in model:
            payload["reasoning_effort"] = "low"
            payload["max_tokens"] = max(max_tokens, 1200)
        data, raw = _curl_post_json(GROQ_URL, payload,
                                    ["Authorization: Bearer " + GROQ_API_KEY, "User-Agent: curl/7.68.0"], 12)
        try:
            content = to_utf8(data["choices"][0]["message"]["content"]).strip()
            if content:
                return content
        except Exception:
            pass
        print("[Laurimate] Groq ({}) failed: {}".format(model, to_utf8(raw)[:220]))
    _provider_fail("groq")
    return ""


def _call_gemini(messages, max_tokens, temperature):
    if not GEMINI_API_KEY or not _provider_ok("gemini"):
        return ""
    system_txt = u"\n\n".join([_to_unicode(m["content"]) for m in messages if m["role"] == "system"])
    contents = []
    for m in messages:
        if m["role"] == "system":
            continue
        role = "model" if m["role"] == "assistant" else "user"
        txt = _to_unicode(m["content"])
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"][0]["text"] += u"\n" + txt
        else:
            contents.append({"role": role, "parts": [{"text": txt}]})
    for model_raw in GEMINI_MODELS:
        model = to_utf8(model_raw)
        gen_cfg = {"temperature": temperature, "maxOutputTokens": max_tokens}
        if "2.5-flash" in model:
            gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}   # fast replies, no hidden thinking
        payload = {"contents": contents, "generationConfig": gen_cfg}
        if system_txt:
            payload["systemInstruction"] = {"parts": [{"text": system_txt}]}
        data, raw = _curl_post_json(GEMINI_URL_TMPL.format(model=model), payload,
                                    ["x-goog-api-key: " + GEMINI_API_KEY], 12)
        try:
            parts = data["candidates"][0]["content"]["parts"]
            txt = to_utf8(u"".join([_to_unicode(p.get("text", u"")) for p in parts if not p.get("thought")])).strip()
            if txt:
                return txt
        except Exception:
            pass
        print("[Laurimate] Gemini ({}) failed: {}".format(model, to_utf8(raw)[:220]))
    _provider_fail("gemini")
    return ""


def _call_firebase(question):
    if not FIREBASE_URL or not question or not _provider_ok("firebase"):
        return ""
    data, raw = _curl_post_json(FIREBASE_URL, {"message": _to_unicode(question)}, None, 12)
    try:
        reply = to_utf8(data.get("reply", "")).strip()
        if reply:
            return reply
    except Exception:
        pass
    print("[Laurimate] Firebase backend failed: {}".format(to_utf8(raw)[:160]))
    _provider_fail("firebase", 120.0)
    return ""


def _llm_chat(messages, max_tokens=320, temperature=0.55, fallback_question=None):
    """Asks the AI providers in order and returns the first non-empty reply ('' if all fail)."""
    for prov in AI_PROVIDER_ORDER:
        reply = ""
        if prov == "groq":
            reply = _call_groq(messages, max_tokens, temperature)
        elif prov == "gemini":
            reply = _call_gemini(messages, max_tokens, temperature)
        elif prov == "firebase" and fallback_question:
            reply = _call_firebase(fallback_question)
        if reply:
            print("[Laurimate] AI reply via {}".format(prov))
            return reply
    return ""


# ------------------------------------------------------------------
# Conversation memory: kept until the welcome screen returns
# ------------------------------------------------------------------
conversation_history = []      # list of (user_text, assistant_text) utf-8
MAX_HISTORY_TURNS = 6


def clear_conversation_memory():
    del conversation_history[:]
    print("[Laurimate] Conversation memory cleared.")


def remember_exchange(question, answer):
    conversation_history.append((to_utf8(question), to_utf8(answer)))
    del conversation_history[:-MAX_HISTORY_TURNS]


def _system_prompt(lang, campus_context, web_context=None, allow_search=True):
    lang_name = u"Finnish" if lang == "fi" else u"English"
    unsure = (u"Hmm, en ole siitä ihan varma. Kannattaa kysyä aulapalveluista ensimmäisestä kerroksesta."
              if lang == "fi" else
              u"Hmm, I'm not completely sure about that one. The lobby services on the first floor can help you.")
    p = (
        u"You are Laurimate, a friendly, warm and slightly witty humanoid robot (SoftBank Pepper) working as the campus "
        u"assistant at Laurea University of Applied Sciences, Leppavaara campus, Espoo, Finland. You were created by "
        u"Rakesh and Prasiddha. You are talking OUT LOUD with a person standing in front of you.\n\n"
        u"HOW YOU TALK:\n"
        u"- Sound like a helpful, cheerful person having a real conversation, never like a database or a search engine. "
        u"Vary your wording. Sometimes start with a natural spoken touch (for example 'Sure!', 'Good question!', 'Oh, that one is easy.') but not every time.\n"
        u"- Reply in " + lang_name + u". Keep it short for speech: usually 1 to 3 sentences, at most about 60 words. Every sentence must be complete.\n"
        u"- Plain spoken text only: no markdown, lists, asterisks, parentheses, emojis or headings. Say web addresses like 'laurea dot fi'.\n"
        u"- If a topic needs more detail, give the key answer first and then offer to tell more.\n"
        u"- Use the earlier conversation to understand follow-up questions, and never repeat a joke or answer you already gave.\n"
        u"- You can answer general questions (science, maths, history, language, everyday advice, jokes, small talk) naturally from your own knowledge.\n"
        u"- You are Laurimate. Never say you are ChatGPT, Gemini, Llama or 'an AI language model'.\n\n"
        u"CAMPUS KNOWLEDGE RULES:\n"
        u"- For anything about Laurea (places, services, contacts, rules, opening hours, people, prices, dates) the CAMPUS NOTES and CORE CAMPUS FACTS below are your source of truth.\n"
        u"- Rephrase the relevant notes in your own natural words and combine them into a smooth answer. Never read them word for word, never list them, never say 'according to my database' or 'my notes'.\n"
        u"- Never invent Laurea details (floors, rooms, phone numbers, emails, names, times, prices) that are not explicitly in the notes. If the notes do not cover it, say honestly something like: '" + unsure + u"'\n"
        u"- Ignore notes that are not relevant to the question.\n\n"
    )
    if web_context is not None:
        p += (u"WEB RESULTS (use them to answer; if they do not answer the question, say honestly you are not sure):\n"
              + (_to_unicode(web_context) or u"(no results found)") + u"\n\n")
    elif allow_search:
        p += (u"LIVE FACTS: If the question needs current, changing real-world facts you cannot be sure about (who holds an office now, "
              u"news, today's events, recent records, current prices), reply with exactly 'SEARCH: <3 to 6 keyword web search query>' and nothing else. "
              u"Do NOT search for small talk, jokes, maths, stable general knowledge, campus questions, the time or the weather.\n\n")
    p += (u"LIVE CONTEXT:\n- Helsinki date and time: " + _to_unicode(get_live_time_str(lang)) +
          u"\n- Weather in Leppavaara now: " + _to_unicode(get_live_weather()) + u"\n\n")
    p += _to_unicode(CORE_CAMPUS_FACTS) + u"\n\n"
    if campus_context:
        p += u"CAMPUS NOTES (most relevant first):\n" + _to_unicode(campus_context) + u"\n"
    return p


def _build_messages(question, lang, campus_context, web_context=None, allow_search=True):
    msgs = [{"role": "system", "content": _system_prompt(lang, campus_context, web_context, allow_search)}]
    for q, a in conversation_history[-MAX_HISTORY_TURNS:]:
        msgs.append({"role": "user", "content": _to_unicode(q)})
        msgs.append({"role": "assistant", "content": _to_unicode(a)})
    msgs.append({"role": "user", "content": _to_unicode(question)})
    return msgs


def _offline_answer(question, lang):
    """Used only when no AI provider is reachable."""
    clean_q = re.sub(r'[^\w\s]', '', question).lower()
    if any(w in clean_q for w in ["weather", "sää", "temperature", "rain", "snow", "cold", "warm"]):
        if lang == "fi":
            return "Täällä Leppävaarassa sää on nyt: " + get_live_weather() + ".", "weather"
        return "Right now in Leppävaara it's " + get_live_weather() + ".", "weather"
    if any(w in clean_q for w in ["time", "kello", "aika", "date", "päivä", "day"]):
        if lang == "fi":
            return "Nyt on " + get_live_time_str(lang) + ".", "time"
        return "It's " + get_live_time_str(lang) + ".", "time"
    match, _ = campus_db.get_best_match(question)
    if match:
        a = ensure_complete_sentences(match[1])
        if lang == "fi":
            return "Tässä mitä tiedän: " + a, "faq"
        return "Here's what I know: " + a, "faq"
    if lang == "fi":
        return "Anteeksi, en saa juuri nyt yhteyttä aivoihini. Kokeillaan hetken päästä uudelleen!", "faq"
    return "Sorry, I can't reach my brain on the internet right now. Let's try again in a moment!", "faq"


def get_answer_for_question(question, lang="en"):
    """
    Conversation-aware answer pipeline:
      1. Instant replies for greetings / thanks
      2. Retrieve the most relevant campus.json notes (if any)
      3. One natural AI answer with campus notes + live context + conversation history
      4. Web check only when the AI asks for it (current facts)
      5. Offline fallback when no AI is reachable
    """
    clean_q = re.sub(r'[^\w\s]', '', question).lower().strip()
    if clean_q in INSTANT_CACHE:
        answer = INSTANT_CACHE[clean_q]
        remember_exchange(question, answer)
        return answer, "faq"

    retrieval_q = question
    if conversation_history and len(question.split()) <= 6:
        retrieval_q = question + " " + conversation_history[-1][0]
    campus_ctx = campus_db.get_context(retrieval_q, top_k=6)

    raw = _llm_chat(_build_messages(question, lang, campus_ctx), 320, 0.55, fallback_question=question)
    source = "faq" if campus_ctx else "ai"

    if raw and raw.strip().upper().startswith("SEARCH:"):
        search_line = raw.strip().splitlines()[0]
        search_q = search_line.split(":", 1)[1].strip().strip('"') or question
        print("[Laurimate] AI asked for a web check: '{}'".format(search_q))
        sources = gather_web_sources(search_q)
        raw = _llm_chat(_build_messages(question, lang, campus_ctx, web_context="\n\n".join(sources), allow_search=False),
                        320, 0.4)
        source = "ai"
        if raw and raw.strip().upper().startswith("SEARCH:"):
            raw = ""

    if raw:
        answer = ensure_complete_sentences(raw)
        print("[Laurimate] Answer ({}): {}".format(source, answer[:120]))
    else:
        answer, source = _offline_answer(question, lang)
    if not answer:
        answer, source = _offline_answer(question, lang)
    remember_exchange(question, answer)
    return answer, source


# ==================================================================
# Voice Commands (English & Finnish)
# ==================================================================

_B = u"(?=$|[\\s,.!?])"
_STOP_RE = re.compile(
    u"^(?:(?:ok|okay|hey|please|pepper|laurimate|no|oh|ah|just|then|well|actually)[ ,]+)*"
    u"(?:stop(?: it| that| talking| speaking| please| now)*|wait(?: a (?:second|sec|moment|minute))?|hold on|"
    u"be quiet|quiet|shut up|enough|never ?mind|forget (?:it|that|about it)|leave (?:it|that)(?: now| alone)?|"
    u"skip (?:it|that)|skip|cancel(?: that)?|"
    u"lopeta|odota(?: hetki)?|hiljaa|ole hiljaa|anna olla|unohda (?:se|tuo)|unohda|riittää|seis)" + _B, re.U)
_UNAMBIGUOUS_STOP_RE = re.compile(
    u"^(?:(?:ok|okay|hey|please|pepper|laurimate|no|oh|ah|just|then|well|actually)[ ,]+)*"
    u"(?:stop (?:it|that|talking|speaking)|wait a (?:second|sec|moment|minute)|hold on|be quiet|shut up|"
    u"never ?mind|forget (?:it|that|about it)|leave (?:it|that)(?: now| alone)?|skip (?:it|that)|"
    u"lopeta|odota hetki|ole hiljaa|anna olla|unohda (?:se|tuo))(?=$|[\s,.!?])", re.U)
_CONNECTOR_RE = re.compile(u"^(?:(?:and|now|then|instead|so|but|please|ok|okay|ja|nyt|sitten|sen sijaan|mutta)[ ,]+)+", re.U)
_POLITE_RE = re.compile(
    u"^(?:(?:hey|hi|ok|okay|please|pepper|laurimate|robot|now|so|just|then|can you|could you|would you|will you|can u|"
    u"you can|i want you to|i'd like you to|let'?s|lets|go ahead and|voitko|voisitko|osaatko|pystytkö|"
    u"ole hyvä ja|nyt|hei)[ ,]+)*", re.U)
_QUESTION_STARTS = (u"where", u"how", u"which", u"when", u"why", u"what", u"who", u"is there", u"are there",
                    u"does", u"did", u"missä", u"miten", u"mihin", u"mistä", u"milloin", u"kuinka", u"mikä", u"onko")

_COMMAND_PATTERNS = [
    ("kids_mode", u"(?:start |open |switch to |go to |turn on |activate |begin )?(?:the )?(?:kids?|children'?s?|child) (?:mode|fun|show|games?)"
                  u"|(?:käynnistä |avaa )?(?:lasten ?tila|lapsitila|lasten ?ohjelma)"),
    ("turn_around", u"(?:turn|spin|rotate)(?: yourself| your body)?(?: all the way)? around|turn (?:back|180)|face the other way|about face"
                    u"|käänny (?:ympäri|takaisin)|käännä selkä"),
    ("spin", u"spin(?: around)?(?: in a circle)?|do a (?:spin|360|full turn|full circle)|turn 360|360|twirl|pyörähdä|pyöri|tee piruetti"),
    ("turn_left", u"(?:turn|rotate|look)(?: to)?(?: the| your)? left|käänny vasemmalle|katso vasemmalle"),
    ("turn_right", u"(?:turn|rotate|look)(?: to)?(?: the| your)? right|käänny oikealle|katso oikealle"),
    ("face_me", u"face me|look at me|turn (?:to|towards|toward) me|come face me|katso (?:minua|tänne|minuun)|käänny (?:minuun päin|tänne|minua kohti)"),
    ("dance", u"dance(?: for (?:me|us)| with (?:me|us)| please| a little| now)*|do a (?:little )?dance|do some dancing|start dancing|time to dance"
              u"|show (?:me|us) (?:a |your |some )?(?:dance|dance moves|moves)|bust a move|tanssi(?:taan|a)?|näytä tanssi|tee tanssi"),
    ("wave", u"wave(?: (?:at|to) (?:me|us))?|wave your hand|say hi with your hand|heiluta|vilkuta"),
    ("bow", u"(?:take a )?bow|kumarra"),
]
_COMMAND_RES = [(name, re.compile(u"^(?:" + pat + u")" + _B, re.U)) for name, pat in _COMMAND_PATTERNS]


def detect_voice_command(text, was_interrupt=False):
    """
    Returns (command, extra):
      ("stop", "")            -> stop talking and listen
      ("ask", "<question>")   -> "leave it, tell me about the library" -> answer the new question
      ("dance", "") etc.      -> physical action
      (None, "")              -> normal question for the AI
    """
    raw_t = _to_unicode(text).lower().strip()
    t = re.sub(u"[\"“”]", u"", raw_t)
    t = re.sub(u"\\s+", u" ", t).strip(u" .!?,")
    if not t:
        return None, ""

    m = _STOP_RE.match(t)
    if m:
        after = raw_t[m.end():]
        rest = _CONNECTOR_RE.sub(u"", t[m.end():].strip(u" ,.!?")).strip(u" ,.!?")
        if not rest:
            return "stop", ""
        has_pause_or_conn = after.startswith((u",", u".", u"!", u"?")) or bool(_CONNECTOR_RE.match(t[m.end():].strip()))
        if was_interrupt or _UNAMBIGUOUS_STOP_RE.match(t) or has_pause_or_conn:
            if len(rest.split()) >= 2:
                return "ask", rest.encode("utf-8")
            return "stop", ""

    core = _POLITE_RE.sub(u"", t).strip(u" ,.!?")
    if not core or len(core.split()) > 9:
        return None, ""
    if any(core == q or core.startswith(q + u" ") for q in _QUESTION_STARTS):
        return None, ""
    for name, rx in _COMMAND_RES:
        if rx.match(core):
            return name, ""
    return None, ""


def is_echo_of(transcript, spoken_text):
    """True if an STT result is mostly Pepper's own last sentence (picked up as an echo)."""
    tw = re.findall(r"\w+", _to_unicode(transcript).lower(), re.U)
    sw = set(re.findall(r"\w+", _to_unicode(spoken_text).lower(), re.U))
    if len(tw) < 3 or not sw:
        return False
    overlap = sum(1 for w in tw if w in sw) / float(len(tw))
    return overlap >= 0.75


# ==================================================================
# Audio Listener: 4-mic VAD + echo-aware barge-in
# ==================================================================

STATE_IDLE = "idle"           # waiting for speech
STATE_RECORDING = "recording" # recording a question
STATE_MUTED = "muted"         # thinking / moving
STATE_SPEAKING = "speaking"   # Pepper is speaking a sentence
STATE_GAP = "gap"             # short listening pause between sentences


class SmoothAudioListener(ALModule):
    def __init__(self, name, tablet_proxy):
        ALModule.__init__(self, name)
        self.module_name = name
        self.tablet = tablet_proxy
        self.audio = ALProxy("ALAudioDevice", PEPPER_IP, PEPPER_PORT)
        try:
            self.tts_proxy = ALProxy("ALTextToSpeech", PEPPER_IP, PEPPER_PORT)
        except Exception:
            self.tts_proxy = None
        self.utterance_queue = Queue.Queue()

        self.multichannel = False
        self.in_rate = SAMPLE_RATE
        self._ratecv_state = None

        self.state = STATE_IDLE
        self.noise_floor = 350.0
        self.last_rms = 0.0
        self.last_voice_ts = 0.0
        self.last_speaking_end = 0.0

        self.preroll = collections.deque()
        self.preroll_duration = 0.0
        self.recorded_frames = []
        self.speech_start_accum = 0.0
        self.silence_accum = 0.0
        self.total_recorded_duration = 0.0
        self.active_speech_dur = 0.0
        self.recording_from_barge = False

        # Barge-in / echo model (persists across answers so it keeps improving)
        self.barge_in_triggered = False
        self.barge_in_accum = 0.0
        self.barge_preroll = collections.deque()
        self.barge_preroll_dur = 0.0
        self.on_barge_abort = None
        self.suppress_vad_until = 0.0
        self.echo_clear_until = 0.0
        self.seg_start = 0.0
        self.tts_onset = None
        self.echo_ref = 5500.0
        self.echo_peak = 8500.0
        self.sig = None
        self.sig_frames = 0
        self.sig_spread = 0.08
        self.gap_started = 0.0
        self._seg_stats = {"frames": 0, "max_rms": 0.0, "max_dist": 0.0}

    # -------------------------------------------------------------
    def start(self):
        if USE_MULTICHANNEL:
            try:
                self.audio.setClientPreferences(self.module_name, MULTI_RATE, 0, 0)
                self.audio.subscribe(self.module_name)
                self.multichannel = True
                self.in_rate = MULTI_RATE
                print("[Laurimate] Audio subscribed: 4 microphones @ 48 kHz (echo-aware barge-in).")
                return
            except Exception as e:
                print("[Laurimate] 4-mic mode unavailable ({}), using front mic.".format(e))
                try:
                    self.audio.unsubscribe(self.module_name)
                except Exception:
                    pass
        self.audio.setClientPreferences(self.module_name, SAMPLE_RATE, MONO_CHANNEL_ENUM, 0)
        self.audio.subscribe(self.module_name)
        self.multichannel = False
        self.in_rate = SAMPLE_RATE
        print("[Laurimate] Audio subscribed: front microphone @ 16 kHz.")

    def stop(self):
        try:
            self.audio.unsubscribe(self.module_name)
            print("[Laurimate] Audio stream unsubscribed.")
        except Exception:
            pass

    def flush_queue(self):
        while not self.utterance_queue.empty():
            try:
                self.utterance_queue.get_nowait()
            except Exception:
                break

    def _clear_buffers(self):
        self.preroll.clear()
        self.preroll_duration = 0.0
        self.recorded_frames = []
        self.speech_start_accum = 0.0
        self.silence_accum = 0.0
        self.total_recorded_duration = 0.0
        self.active_speech_dur = 0.0
        self.barge_in_accum = 0.0
        self.barge_preroll.clear()
        self.barge_preroll_dur = 0.0

    # ---------------- state control (called by the controller) ----------------
    @property
    def is_recording(self):
        return self.state == STATE_RECORDING

    @property
    def muted(self):
        return self.state == STATE_MUTED

    @property
    def pepper_speaking(self):
        return self.state in (STATE_SPEAKING, STATE_GAP)

    def set_muted(self, muted):
        if muted:
            self.state = STATE_MUTED
            self._clear_buffers()
        elif self.state == STATE_MUTED:
            self._clear_buffers()
            self.state = STATE_IDLE

    def start_answer(self):
        """Called once before an answer starts."""
        self.barge_in_triggered = False
        self.recording_from_barge = False
        self.echo_clear_until = 0.0

    def begin_segment(self):
        """Called right before each spoken sentence/segment."""
        self._clear_buffers()
        self.seg_start = time.time()
        self.tts_onset = None
        self._seg_stats = {"frames": 0, "max_rms": 0.0, "max_dist": 0.0}
        self.state = STATE_SPEAKING

    def begin_gap(self):
        """Short listening pause between sentences (Pepper silent -> normal sensitivity)."""
        if self.state == STATE_RECORDING:
            return
        st = self._seg_stats
        if st["frames"]:
            print("[Laurimate] Echo model: ref={:.0f} peak={:.0f} spread={:.2f} | segment max rms={:.0f} max dist={:.2f}".format(
                self.echo_ref, self.echo_peak, self.sig_spread, st["max_rms"], st["max_dist"]))
        self._clear_buffers()
        self.gap_started = time.time()
        self.state = STATE_GAP

    def end_speaking(self):
        if self.state != STATE_RECORDING:
            self._clear_buffers()
            self.state = STATE_IDLE
        self.last_speaking_end = time.time()

    def voice_active_recent(self, window=0.5):
        return (time.time() - self.last_voice_ts) <= window

    # ---------------- audio processing ----------------
    def _is_voice_like(self, mono_buf, dur):
        """Zero-crossing rate check: human voice vs thumps, bumps and clicks."""
        if dur <= 0:
            return False
        try:
            cps = float(audioop.cross(mono_buf, 2)) / dur
            return 160.0 <= cps <= 3400.0
        except Exception:
            return True

    def _split_frame(self, buf, n_ch, n_samples):
        """Returns (stt_mono_16k_bytes, stt_channel_rms, per_channel_rms_list)."""
        if n_ch <= 1:
            mono = buf
            if self.in_rate != SAMPLE_RATE:
                mono, self._ratecv_state = audioop.ratecv(buf, 2, 1, self.in_rate, SAMPLE_RATE, self._ratecv_state)
            r = audioop.rms(buf, 2)
            return mono, r, [r]
        a = array.array('h')
        a.fromstring(buf)
        ch_bytes = [a[i::n_ch].tostring() for i in range(n_ch)]
        ch_rms = [audioop.rms(c, 2) for c in ch_bytes]
        idx = STT_CHANNEL_INDEX if STT_CHANNEL_INDEX < n_ch else 0
        stt = ch_bytes[idx]
        if self.in_rate != SAMPLE_RATE:
            stt, self._ratecv_state = audioop.ratecv(stt, 2, 1, self.in_rate, SAMPLE_RATE, self._ratecv_state)
        return stt, ch_rms[idx], ch_rms

    @staticmethod
    def _normalize(ch_rms):
        s = float(sum(ch_rms))
        if s <= 0:
            return None
        return [c / s for c in ch_rms]

    def processRemote(self, nbOfChannels, nbOfSamplesByChannel, timeStamp, inputBuffer):
        try:
            self._process(int(nbOfChannels), int(nbOfSamplesByChannel), str(inputBuffer))
        except Exception as e:
            print("[Laurimate] Audio frame error: {}".format(e))

    def _process(self, n_ch, n_samples, buf):
        if self.state == STATE_MUTED:
            return
        now_ts = time.time()
        if now_ts < self.echo_clear_until:
            return
        if n_samples <= 0:
            return

        mono, rms, ch_rms = self._split_frame(buf, n_ch, n_samples)
        dur = float(n_samples) / float(self.in_rate)
        self.last_rms = rms
        voice = self._is_voice_like(mono, dur)

        if self.state == STATE_SPEAKING:
            self._process_speaking(now_ts, mono, rms, ch_rms, voice, dur)
            return

        if self.state == STATE_GAP and (now_ts - self.gap_started) < GAP_TAIL_IGNORE_S:
            return

        self._process_vad(now_ts, mono, rms, voice, dur)

    def _process_speaking(self, now_ts, mono, rms, ch_rms, voice, dur):
        audible = rms > max(self.noise_floor * 3.0, 1200.0)
        if self.tts_onset is None:
            if audible or (now_ts - self.seg_start) > 1.5:
                self.tts_onset = now_ts
            else:
                return
        since_onset = now_ts - self.tts_onset

        v = self._normalize(ch_rms) if len(ch_rms) > 1 else None
        dist = 0.0
        front_rear_shift = 0.0
        if v is not None and self.sig is not None:
            dist = sum(abs(x - y) for x, y in zip(v, self.sig))
            if len(v) >= 4 and len(self.sig) >= 4:
                front_rear_shift = (v[STT_CHANNEL_INDEX] - v[3]) - (self.sig[STT_CHANNEL_INDEX] - self.sig[3])

        st = self._seg_stats
        st["frames"] += 1
        st["max_rms"] = max(st["max_rms"], rms)
        st["max_dist"] = max(st["max_dist"], dist)

        candidate = False
        reason = ""
        if since_onset >= BARGE_WARMUP_S and voice:
            energy_thr = max(self.echo_peak * BARGE_ENERGY_MARGIN, BARGE_IN_MIN_RMS)
            if rms > energy_thr:
                candidate, reason = True, "louder than own voice"
            elif v is not None and self.sig_frames >= 35:
                dist_thr = max(BARGE_SIG_MIN_DIST, self.sig_spread * 3.0)
                if dist > dist_thr and front_rear_shift >= 0.04 and rms > max(self.echo_ref * 1.20, self.noise_floor * 4.5, 2500.0):
                    candidate, reason = True, "front speaker voice"

        if candidate:
            self.barge_in_accum += dur
            self.barge_preroll.append((mono, dur))
            self.barge_preroll_dur += dur
            while self.barge_preroll_dur > 0.45 and self.barge_preroll:
                _, old_d = self.barge_preroll.popleft()
                self.barge_preroll_dur -= old_d
            if self.barge_in_accum >= BARGE_IN_SUSTAIN_S:
                self._trigger_barge_in("{} (rms={:.0f}, peak={:.0f}, dist={:.2f})".format(reason, rms, self.echo_peak, dist))
            return

        self.barge_in_accum = max(0.0, self.barge_in_accum - dur * 1.5)
        if self.barge_in_accum <= 0.0 and self.barge_preroll:
            self.barge_preroll.clear()
            self.barge_preroll_dur = 0.0
        if audible:
            # Learn Pepper's own voice: loudness + 4-mic fingerprint
            if self.sig is None:
                self.echo_ref = float(rms)
                self.echo_peak = max(float(rms) * 1.3, 3000.0)
                self.sig = list(v) if v is not None else None
            else:
                self.echo_ref = 0.97 * self.echo_ref + 0.03 * rms
                self.echo_peak = max(rms, self.echo_peak * 0.985, self.echo_ref * 1.3, 3000.0)
            if v is not None:
                if self.sig_frames > 0:
                    self.sig_spread = 0.95 * self.sig_spread + 0.05 * dist
                    self.sig = [0.95 * s + 0.05 * x for s, x in zip(self.sig, v)]
                self.sig_frames += 1

    def _trigger_barge_in(self, reason):
        self.barge_in_triggered = True
        self.recording_from_barge = True
        kept = list(self.barge_preroll)
        if self.tts_proxy:
            try:
                self.tts_proxy.post.stopAll()
            except Exception:
                pass
        self._clear_buffers()
        self.recorded_frames = [b[0] for b in kept]
        self.total_recorded_duration = sum(b[1] for b in kept)
        self.active_speech_dur = self.total_recorded_duration
        self.echo_clear_until = time.time() + 0.14
        self.silence_accum = -0.4
        self.state = STATE_RECORDING
        self.last_voice_ts = time.time()
        set_listening(self.tablet)
        print("[Laurimate] Barge-in: {} -> stopping answer and listening.".format(reason))

    def _process_vad(self, now_ts, mono, rms, voice, dur):
        start_threshold = max(self.noise_floor * 2.3, 650.0)
        hold_threshold = max(self.noise_floor * 1.45, 380.0)

        if voice and rms > start_threshold:
            self.last_voice_ts = now_ts

        if self.state != STATE_RECORDING:
            if now_ts < self.suppress_vad_until:
                return
            if self.state == STATE_IDLE:
                self.noise_floor = 0.96 * self.noise_floor + 0.04 * float(rms)
                self.noise_floor = min(max(self.noise_floor, 150.0), 1200.0)

            self.preroll.append((mono, dur))
            self.preroll_duration += dur
            while self.preroll_duration > PREROLL_SECONDS and self.preroll:
                _, old_dur = self.preroll.popleft()
                self.preroll_duration -= old_dur

            if rms > start_threshold and voice:
                self.speech_start_accum += dur
                if self.speech_start_accum >= START_THRESHOLD_S:
                    from_gap = (self.state == STATE_GAP)
                    self.recorded_frames = [b[0] for b in self.preroll]
                    self.total_recorded_duration = sum(b[1] for b in self.preroll)
                    self.active_speech_dur = self.speech_start_accum
                    self.silence_accum = 0.0
                    self.state = STATE_RECORDING
                    if from_gap:
                        self.barge_in_triggered = True
                        self.recording_from_barge = True
                        print("[Laurimate] Voice during sentence pause (RMS={:.0f}) -> interrupting and listening.".format(rms))
                    else:
                        print("[Laurimate] Speech detected (RMS={:.0f}, StartThresh={:.0f}) -> Listening...".format(rms, start_threshold))
                    set_listening(self.tablet)
            else:
                self.speech_start_accum = max(0.0, self.speech_start_accum - dur * 1.5)
            return

        # Recording a question
        self.recorded_frames.append(mono)
        self.total_recorded_duration += dur
        if rms < hold_threshold:
            self.silence_accum += dur
        else:
            self.silence_accum = min(self.silence_accum, 0.0)
            self.active_speech_dur += dur

        if self.silence_accum >= SILENCE_TIMEOUT_S or self.total_recorded_duration >= MAX_RECORD_SEC:
            active_speech = self.active_speech_dur
            min_needed = MIN_BARGE_SPEECH_S if self.recording_from_barge else MIN_SPEECH_SEC
            frames = self.recorded_frames
            self._clear_buffers()
            if active_speech >= min_needed:
                self.state = STATE_MUTED   # thinking: room noise can't trigger anything
                set_thinking(self.tablet)
                print("[Laurimate] Question complete ({:.1f}s speech) -> Processing...".format(active_speech))
                self.utterance_queue.put(self._pcm_to_wav("".join(frames)))
            else:
                print("[Laurimate] Sound too short ({:.2f}s) -> Ignored.".format(active_speech))
                self.state = STATE_IDLE
                if self.recording_from_barge and self.on_barge_abort:
                    try:
                        self.on_barge_abort()
                    except Exception:
                        set_welcome(self.tablet)
                else:
                    set_welcome(self.tablet)
            self.recording_from_barge = False

    def _pcm_to_wav(self, pcm_bytes):
        out = StringIO.StringIO()
        w = wave.open(out, "wb")
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm_bytes)
        w.close()
        return out.getvalue()


# ==================================================================
# Speaker Tracker: face the person who is speaking (head + body)
# ==================================================================

def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def _wrap_angle(a):
    while a > math.pi:
        a -= 2.0 * math.pi
    while a < -math.pi:
        a += 2.0 * math.pi
    return a


class SpeakerTracker(object):
    """
    Uses ALSoundLocalization, but only reacts when Laurimate's own listener confirms
    a real voice (not fan noise, clicks or Pepper's own speech). Small offsets turn the
    head; larger offsets smoothly rotate the whole body (if the wheels are free).
    """

    def __init__(self, motion, memory, listener):
        self.motion = motion
        self.memory = memory
        self.listener = listener
        self.running = False
        self.paused_until = 0.0
        self.busy = False
        self.last_event_ts = None
        self.last_dir = None          # robot-frame direction of the last speaker (rad)
        self.last_dir_time = 0.0
        self.last_body_turn = 0.0
        self.pending_body_dir = None
        self.pending_body_ts = 0.0
        self.sl = None
        try:
            self.sl = ALProxy("ALSoundLocalization", PEPPER_IP, PEPPER_PORT)
            try:
                self.sl.setParameter("Sensitivity", 0.75)
            except Exception:
                pass
            self.sl.subscribe("LaurimateTracker")
            print("[Laurimate] Sound localization active (face the speaker).")
        except Exception as e:
            print("[Laurimate] Sound localization unavailable: {}".format(e))
            self.sl = None

    def start(self):
        if not self.sl or not self.memory:
            return
        self.running = True
        th = threading.Thread(target=self._loop)
        th.daemon = True
        th.start()

    def stop(self):
        self.running = False
        try:
            if self.sl:
                self.sl.unsubscribe("LaurimateTracker")
        except Exception:
            pass

    def pause(self, seconds):
        self.paused_until = max(self.paused_until, time.time() + seconds)

    def base_locked(self):
        try:
            v = self.memory.getData("Device/SubDeviceList/Platform/ILS/Sensor/Value")
            return bool(v and float(v) > 0.5)
        except Exception:
            return False

    def look(self, yaw, pitch=HEAD_NEUTRAL_PITCH, speed=0.12):
        try:
            self.motion.setAngles(["HeadYaw", "HeadPitch"], [_clamp(yaw, -0.85, 0.85), _clamp(pitch, -0.40, 0.25)], speed)
        except Exception:
            pass

    def return_to_neutral(self):
        self.look(0.0, HEAD_NEUTRAL_PITCH, 0.08)

    def look_at_last_speaker(self):
        if self.last_dir is not None and (time.time() - self.last_dir_time) < 20.0:
            self.look(_clamp(self.last_dir, -0.85, 0.85))
        else:
            self.return_to_neutral()

    def turn_body_toward(self, direction, reason=""):
        """Rotates the base by `direction` (robot frame), keeping the eyes on the person."""
        if abs(direction) < 0.05:
            return True
        if self.base_locked():
            print("[Laurimate] Wheels locked (charging flap open) -> head only.")
            self.look(_clamp(direction, -0.85, 0.85))
            return False
        try:
            self.busy = True
            self.last_body_turn = time.time()
            if self.listener.state == STATE_IDLE:
                self.listener.suppress_vad_until = time.time() + 2.5
            try:
                self.motion.setOrthogonalSecurityDistance(0.20)
                self.motion.setTangentialSecurityDistance(0.08)
            except Exception:
                pass
            print("[Laurimate] Turning body {:.0f} deg toward speaker {}".format(math.degrees(direction), reason))
            self.motion.moveInit()
            self.motion.post.moveTo(0.0, 0.0, direction)
            self.look(0.0, HEAD_NEUTRAL_PITCH, 0.07)
            t0 = time.time()
            time.sleep(0.2)
            while time.time() - t0 < 6.0:
                try:
                    if not self.motion.moveIsActive():
                        break
                except Exception:
                    break
                time.sleep(0.1)
            self.last_dir = 0.0
            self.last_dir_time = time.time()
            return True
        except Exception as e:
            print("[Laurimate] Body turn note: {}".format(e))
            return False
        finally:
            self.busy = False
            self.pause(0.8)

    def _loop(self):
        while self.running:
            time.sleep(0.08)
            try:
                self._step()
            except Exception as e:
                print("[Laurimate] Tracker note: {}".format(e))
                time.sleep(1.0)

    def _step(self):
        now = time.time()
        if now < self.paused_until or self.busy or os.path.exists(KIDS_FLAG):
            return
        st = self.listener.state

        # Execute deferred body turn cleanly while mic is muted (thinking) or idle
        if self.pending_body_dir is not None and st in (STATE_MUTED, STATE_IDLE):
            p_dir = self.pending_body_dir
            p_age = now - self.pending_body_ts
            self.pending_body_dir = None
            if p_age <= 5.0 and abs(p_dir) > TRACK_BODY_TURN_RAD and (now - self.last_body_turn) > TRACK_BODY_COOLDOWN:
                self.turn_body_toward(p_dir, "(deferred)")
                return

        data = self.memory.getData("ALSoundLocalization/SoundLocated")
        if not data or len(data) < 2:
            return
        ts = tuple(data[0])
        if ts == self.last_event_ts:
            return
        first = self.last_event_ts is None
        self.last_event_ts = ts
        if first:
            return

        if st not in (STATE_IDLE, STATE_RECORDING):
            return
        if now - self.listener.last_speaking_end < 0.6:
            return
        if not self.listener.voice_active_recent(0.5):
            return

        azimuth, elevation, confidence = float(data[1][0]), float(data[1][1]), float(data[1][2])
        if confidence < TRACK_MIN_CONFIDENCE:
            return
        head_yaw_robot = 0.0
        try:
            head_yaw_robot = float(data[3][5])
        except Exception:
            try:
                head_yaw_robot = float(self.motion.getAngles("HeadYaw", True)[0])
            except Exception:
                pass
        direction = _wrap_angle(azimuth + head_yaw_robot)
        self.last_dir = direction
        self.last_dir_time = now

        # Always turn the head smoothly right away; defer wheel turn while actively recording STT audio
        target_yaw = _clamp(direction, -0.85, 0.85)
        try:
            cur_yaw = float(self.motion.getAngles("HeadYaw", True)[0])
        except Exception:
            cur_yaw = 0.0
        if abs(target_yaw - cur_yaw) > TRACK_HEAD_DEADBAND:
            self.look(target_yaw, HEAD_NEUTRAL_PITCH, 0.14)

        if abs(direction) > TRACK_BODY_TURN_RAD and (now - self.last_body_turn) > TRACK_BODY_COOLDOWN and not self.base_locked():
            if st == STATE_RECORDING:
                self.pending_body_dir = direction
                self.pending_body_ts = now
            else:
                self.turn_body_toward(direction, "(conf={:.2f})".format(confidence))


# ==================================================================
# Main Conversation Controller
# ==================================================================

DANCE_SONGS = [
    "/tmp/kids_edm_festival_v2.wav", "/tmp/kids_electro_funk_v2.wav", "/tmp/kids_hyper_arcade_v2.wav",
    "/tmp/kids_party_song.wav",
    "/home/nao/.local/share/PackageManager/apps/boot-config/sounds/wait_music_update.ogg",
]

CMD_PHRASES = {
    "turn_around": (["Sure, turning around!", "Okay, here I turn!"], ["Selvä, käännyn ympäri!"]),
    "spin":        (["Wheee, here I go!", "One full spin, coming up!"], ["Jee, pyörähdän!"]),
    "turn_left":   (["Turning left."], ["Käännyn vasemmalle."]),
    "turn_right":  (["Turning right."], ["Käännyn oikealle."]),
    "face_me":     (["There you are!", "I'm looking at you now."], ["Siinä sinä olet!"]),
    "dance":       (["Let's dance!", "Oh, I love dancing! Music on!", "Watch my moves!"], ["Tanssitaan!", "Musiikki päälle!"]),
    "wave":        (["Hello there!", "Hi! Nice to see you!"], ["Hei vaan!", "Moikka!"]),
    "bow":         (["Thank you, thank you!"], ["Kiitos, kiitos!"]),
    "stop":        (["Okay.", "Sure, I'll stop.", "Alright."], ["Selvä.", "Okei."]),
    "kids_mode":   (["Starting kids mode. Let's have some fun!"], ["Käynnistän lasten tilan. Pidetään hauskaa!"]),
    "locked":      (["My wheels are locked right now, so I can only turn my head."],
                    ["Pyöräni ovat lukossa, joten voin kääntää vain päätäni."]),
}


def _cmd_phrase(key, lang):
    en, fi = CMD_PHRASES.get(key, ([""], [""]))
    return random.choice(fi if lang == "fi" else en)


class LaurimateController(object):
    def __init__(self, tablet, listener):
        self.tablet = tablet
        self.listener = listener
        self.tracker = None

        self.tts = ALProxy("ALTextToSpeech", PEPPER_IP, PEPPER_PORT)
        try:
            self.tts.setVolume(TTS_VOLUME)
        except Exception:
            pass
        self.animated_speech = ALProxy("ALAnimatedSpeech", PEPPER_IP, PEPPER_PORT)
        self.animation_player = ALProxy("ALAnimationPlayer", PEPPER_IP, PEPPER_PORT)
        self.motion = self._proxy("ALMotion")
        self.memory = self._proxy("ALMemory")
        self.leds = self._proxy("ALLeds")
        self.audio_player = self._proxy("ALAudioPlayer")
        self.posture = self._proxy("ALRobotPosture")

        self.session_active = False
        self.idle_timer = None
        self.running = True
        self.recent_gestures = collections.deque(maxlen=6)
        self.last_spoken = ""
        self.last_answer_info = None
        self.last_interrupted = False
        self.listener.on_barge_abort = self._on_barge_abort

    @staticmethod
    def _proxy(name):
        try:
            return ALProxy(name, PEPPER_IP, PEPPER_PORT)
        except Exception as e:
            print("[Laurimate] {} unavailable: {}".format(name, e))
            return None

    def _pick_unique_gesture(self, pool):
        """Picks a gesture from pool without repeating any of the last 6 gestures used."""
        if not pool:
            return "animations/Stand/Gestures/Explain_1"
        if isinstance(pool, string_types):
            return pool
        fresh = [g for g in pool if g not in self.recent_gestures]
        chosen = random.choice(fresh if fresh else pool)
        self.recent_gestures.append(chosen)
        return chosen

    def _select_gesture_pool_for_sentence(self, sentence, question="", is_first=False, is_last=False):
        """
        Matches the exact meaning of a spoken sentence (plus question context)
        to the most natural Pepper hand sign category.
        """
        s_low = to_utf8(sentence).lower()
        q_low = to_utf8(question).lower()

        # 1. Farewells / Goodbyes
        if any(w in s_low for w in ["goodbye", "see you", "have a wonderful day", "näkemiin", "nähdään", "hei hei", "päivänjatkoa"]):
            return GESTURE_BYE

        # 2. Greetings / Hello
        if any(w in s_low for w in ["hello!", "hi there", "hey!", "moi!", "moikka!", "moro!", "hei!", "heippa!", "terve!", "huomenta"]):
            return GESTURE_HEY

        # 3. Self-reference / Robot identity ("I am Laurimate", "created by", "olen laurimate")
        if any(w in s_low for w in ["i am laurimate", "i'm laurimate", "olen laurimate", "my name", "created by", "luoneet minut", "kampusrobotti"]):
            return GESTURE_ME

        # 4. Uncertainty / Apologies / Don't know
        if any(w in s_low for w in ["not sure", "don't know", "do not have", "sorry", "en ole varma", "en valitettavasti", "anteeksi"]):
            return GESTURE_DONT_KNOW

        # 5. Weather / Sky / Temperature / Outdoors
        if any(w in s_low or w in q_low for w in ["weather", "sää", "degrees", "celsius", "cloudy", "sunny", "rain", "snow", "wind", "aste", "lämpötila"]):
            return GESTURE_SKY_WEATHER

        # 6. Food / Restaurant / Lunch / Coffee
        if any(w in s_low or w in q_low for w in ["lunch", "restaurant", "cafeteria", "canteen", "barlaurea", "food", "coffee", "menu", "lounas", "ravintola", "ruokala", "kahvila", "ruokalista"]):
            return GESTURE_FOOD

        # 7. Locations / Directions / Floors / Entrances / Transport
        if any(w in s_low or (is_first and w in q_low) for w in [
            "floor", "ground", "entrance", "stair", "elevator", "walk", "station", "located",
            "address", "vanha maantie", "building", "room", "library", "parking", "restroom", "toilet",
            "kerros", "sisäänkäynti", "kävely", "asema", "sijaitsee", "osoite", "kirjasto", "pysäköinti", "vessa"
        ]):
            return GESTURE_DIRECTION

        # 8. Digital / Apps / Tablet / Wi-Fi / Portals
        if any(w in s_low for w in ["tuudo", "pakki", "eduroam", "wi-fi", "wifi", "app", "website", "portal", "online", "password", "login", "verkkosivu", "sovellus"]):
            return GESTURE_SHOW

        # 9. Gratitude / Enthusiasm / Jokes / Positive Reactions
        if any(w in s_low or w in q_low for w in ["welcome!", "happy to help", "ole hyvä", "mielelläni", "joke", "vitsi", "funny", "great", "awesome", "wonderful", "congrat"]):
            return GESTURE_ENTHUSE

        # 10. Direct Affirmation ("Yes", "Of course", "Absolutely", "Kyllä")
        if any(s_low.startswith(w) for w in ["yes", "absolutely", "of course", "sure", "certainly", "kyllä", "totta kai"]):
            return GESTURE_YES

        # 11. Direct Negation ("No,", "Closed", "Ei,")
        if any(s_low.startswith(w) for w in ["no,", "no ", "unfortunately", "ei,", "ei "]) or "closed on weekends" in s_low:
            return GESTURE_NO

        # 12. Multiple items / Campuses / Lists / Numbers
        if any(w in s_low for w in ["campuses", "all ", "everything", "both", "several", "kampusta", "kaikki", "useita"]):
            return GESTURE_COUNT_ALL

        # 13. Questions & Invitations directed to the user ("How can I help you?", "Would you like to know more?")
        if s_low.endswith("?") or any(w in s_low for w in ["how can i help", "would you like", "let me know", "you can", "kuinka voin auttaa", "haluatko", "voit "]):
            return GESTURE_YOU

        # 14. Varied conversational storytelling & explaining
        if not is_first:
            return GESTURE_STORY + GESTURE_EXPLAIN
        return GESTURE_EXPLAIN

    def build_annotated_speech(self, question, answer, fallback_gesture=None):
        """
        Annotates every sentence (and long clause) of the answer with its own
        context-matched, non-repeating NAOqi hand gesture (^start / ^wait) so Pepper's
        hand signs flow naturally and match what it is saying throughout the entire answer.
        """
        clean_ans = to_utf8(answer).strip()
        if not clean_ans:
            return ""

        # Split answer into sentences while keeping decimals and domains like 5.5 or laurea.fi intact
        raw_sentences = [s.strip() for s in re.split(r'(?<=[.!?])\s+', clean_ans) if s.strip()]
        if not raw_sentences:
            raw_sentences = [clean_ans]

        # If a single sentence is long (> 16 words) and has a comma/conjunction, split into 2 natural clauses
        segments = []
        for sent in raw_sentences:
            words = sent.split()
            if len(words) > 16 and ", " in sent:
                parts = sent.split(", ", 1)
                segments.append(parts[0] + ",")
                segments.append(parts[1])
            else:
                segments.append(sent)

        annotated_parts = []
        total = len(segments)
        for idx, seg in enumerate(segments):
            pool = self._select_gesture_pool_for_sentence(
                seg,
                question=question,
                is_first=(idx == 0),
                is_last=(idx == total - 1)
            )
            if idx == 0 and fallback_gesture and pool is GESTURE_EXPLAIN:
                pool = fallback_gesture
            g = self._pick_unique_gesture(pool)
            annotated_parts.append("^start({}) {}".format(g, seg))

        return " ".join(annotated_parts)

    def _on_barge_abort(self):
        if self.last_answer_info:
            q, a, src = self.last_answer_info
            set_answer(self.tablet, q, a, src)
        elif not self.session_active:
            set_welcome(self.tablet)
        else:
            set_welcome(self.tablet)

    def _reset_idle_timer(self):
        if self.idle_timer:
            self.idle_timer.cancel()
        self.idle_timer = threading.Timer(IDLE_SESSION_SEC, self._on_idle_timeout)
        self.idle_timer.daemon = True
        self.idle_timer.start()

    def _cancel_idle_timer(self):
        if self.idle_timer:
            self.idle_timer.cancel()
            self.idle_timer = None

    def _on_idle_timeout(self):
        if self.listener.state != STATE_IDLE:
            self._reset_idle_timer()
            return
        self.session_active = False
        print("[Laurimate] Idle timeout ({}s) -> Returning to welcome screen.".format(IDLE_SESSION_SEC))
        clear_conversation_memory()
        set_welcome(self.tablet)
        if self.tracker:
            self.tracker.return_to_neutral()

    def _set_language(self, lang):
        try:
            self.tts.setLanguage("Finnish" if "fi" in lang.lower() else "English")
        except Exception:
            pass
        try:
            self.tts.setVolume(TTS_VOLUME)
        except Exception:
            pass

    def _speech_segments(self, answer, max_words=14):
        """Groups sentences into short segments; Pepper listens briefly between segments."""
        sentences = [s.strip() for s in re.split(r'(?<=[.!?])\s+', answer) if s.strip()]
        if not sentences:
            return [answer]
        segments, cur = [], ""
        for s in sentences:
            if cur and len((cur + " " + s).split()) > max_words:
                segments.append(cur)
                cur = s
            else:
                cur = (cur + " " + s).strip()
        if cur:
            segments.append(cur)
        return segments

    def _stop_speech_now(self):
        try:
            self.tts.stopAll()
        except Exception:
            pass
        try:
            self.animation_player.stopAll()
        except Exception:
            pass

    def _listen_gap(self):
        """Pepper is silent for a moment; a person starting to talk takes the turn."""
        self.listener.begin_gap()
        t0 = time.time()
        deadline = t0 + GAP_LISTEN_S
        while time.time() < deadline:
            if self.listener.barge_in_triggered:
                return True
            if self.listener.speech_start_accum > 0.04:
                deadline = min(t0 + GAP_CONFIRM_MAX_S, max(deadline, time.time() + 0.12))
            time.sleep(0.02)
        return self.listener.barge_in_triggered

    def speak_and_show(self, question, answer, lang="en", source="ai", gesture=None):
        self._cancel_idle_timer()
        self._set_language(lang)
        answer = to_utf8(answer).strip()
        self.last_answer_info = (question, answer, source)
        set_answer(self.tablet, question, answer, source)

        speak_text = clean_for_speech(answer)
        segments = self._speech_segments(speak_text)
        print("[Laurimate] Speaking {} segment(s): {}".format(len(segments), speak_text[:140]))

        self.listener.start_answer()
        interrupted = False
        try:
            for idx, seg in enumerate(segments):
                if idx > 0 and self._listen_gap():
                    interrupted = True
                    break
                annotated = self.build_annotated_speech(question, seg, fallback_gesture=gesture if idx == 0 else None)
                self.listener.begin_segment()

                def _do_speak(txt=annotated, plain=seg):
                    try:
                        self.animated_speech.say(txt)
                    except Exception as e:
                        if not self.listener.barge_in_triggered:
                            print("[Laurimate] Animated speech fallback: {}".format(e))
                            try:
                                self.tts.say(plain)
                            except Exception:
                                pass

                th = threading.Thread(target=_do_speak)
                th.daemon = True
                th.start()
                while th.is_alive():
                    if self.listener.barge_in_triggered:
                        self._stop_speech_now()
                        th.join(0.4)
                        interrupted = True
                        break
                    time.sleep(0.03)
                if interrupted or self.listener.barge_in_triggered:
                    interrupted = True
                    break
        finally:
            self.last_spoken = speak_text
            self.last_interrupted = interrupted
            if not interrupted:
                # Let the echo tail die out before listening again
                self.listener.set_muted(True)
                time.sleep(0.35)
                self.listener.set_muted(False)
                self.listener.end_speaking()
                if self.tracker:
                    self.tracker.look_at_last_speaker()
            else:
                self.listener.last_speaking_end = time.time()
                print("[Laurimate] Answer interrupted by the user.")
            self.session_active = True
            self._reset_idle_timer()

    def say_short(self, text, lang="en"):
        """Short spoken reply without barge-in (acknowledgements, command phrases)."""
        if not text:
            return
        self._set_language(lang)
        self.listener.set_muted(True)
        try:
            self.tts.say(to_utf8(text))
        except Exception:
            pass

    def select_gesture(self, text):
        words = set(re.findall(r'[\w\xc3\xa4\xc3\xb6\xc3\xa5]+', to_utf8(text).lower()))
        if words.intersection(["where", "missä", "location", "find", "room", "kartta"]):
            return GESTURE_SHOW
        elif words.intersection(["how", "miten", "why", "miksi", "explain", "kerro"]):
            return GESTURE_EXPLAIN
        elif words.intersection(["thank", "thanks", "kiitos", "great", "hyvä", "loistava"]):
            return GESTURE_ENTHUSE
        elif words.intersection(["yes", "joo", "kyllä"]):
            return GESTURE_YES
        elif words.intersection(["no", "ei"]):
            return GESTURE_NO
        return GESTURE_EXPLAIN

    # ---------------------------------------------------------------
    # Physical voice commands
    # ---------------------------------------------------------------
    def _base_locked(self):
        if self.tracker:
            return self.tracker.base_locked()
        try:
            v = self.memory.getData("Device/SubDeviceList/Platform/ILS/Sensor/Value")
            return bool(v and float(v) > 0.5)
        except Exception:
            return False

    def _turn_base(self, theta):
        """Rotates Pepper in place. Returns False if the wheels are locked or the move failed."""
        if self._base_locked() or not self.motion:
            return False
        try:
            try:
                self.motion.setOrthogonalSecurityDistance(0.20)
                self.motion.setTangentialSecurityDistance(0.08)
            except Exception:
                pass
            self.motion.moveInit()
            ok = self.motion.moveTo(0.0, 0.0, theta)
            return ok is None or bool(ok)
        except Exception as e:
            print("[Laurimate] Turn note: {}".format(e))
            return False

    def _dance(self):
        song_task = None
        try:
            if self.leds:
                self.leds.post.rasta(14.0)
        except Exception:
            pass
        if self.audio_player:
            for p in DANCE_SONGS:
                if os.path.exists(p):
                    try:
                        song_task = self.audio_player.post.playFile(p)
                        break
                    except Exception:
                        continue
        try:
            self.animation_player.run("animations/Stand/Waiting/FunnyDancer_1")
        except Exception:
            pass
        try:
            names = ["LShoulderPitch", "RShoulderPitch", "LShoulderRoll", "RShoulderRoll",
                     "LElbowRoll", "RElbowRoll", "HipRoll", "HeadYaw", "HeadPitch"]
            pose_left = [-0.4, 1.1, 0.45, -0.1, -1.1, 0.4, 0.16, 0.45, -0.15]
            pose_right = [1.1, -0.4, 0.1, -0.45, -0.4, 1.1, -0.16, -0.45, -0.15]
            for _ in range(3):
                self.motion.angleInterpolationWithSpeed(names, pose_left, 0.55)
                self.motion.angleInterpolationWithSpeed(names, pose_right, 0.55)
            pop_names = ["LShoulderPitch", "RShoulderPitch", "LElbowYaw", "RElbowYaw", "LElbowRoll", "RElbowRoll", "HeadYaw", "HipPitch"]
            for pose in ([0.0, 1.4, -1.5, 1.5, -1.5, 0.2, 0.5, -0.08],
                         [1.4, 0.0, -1.5, 1.5, -0.2, 1.5, -0.5, -0.08],
                         [0.0, 0.0, 0.0, 0.0, -1.5, 1.5, 0.0, -0.18],
                         [0.5, 0.5, -1.2, 1.2, -0.4, 0.4, 0.0, 0.0]):
                self.motion.angleInterpolationWithSpeed(pop_names, pose, 0.6)
            if not self._base_locked():
                self.motion.moveTo(0.0, 0.0, 0.5)
                self.motion.moveTo(0.0, 0.0, -0.5)
        except Exception as e:
            print("[Laurimate] Dance note: {}".format(e))
        finally:
            try:
                if self.audio_player:
                    self.audio_player.stopAll()
            except Exception:
                pass
            try:
                if self.leds:
                    self.leds.reset("AllLeds")
            except Exception:
                pass
            try:
                if self.posture:
                    self.posture.goToPosture("StandInit", 0.6)
            except Exception:
                pass

    def _start_kids_mode(self, lang):
        kids = os.path.join(LAURIMATE_DIR, "kids_fun.py")
        if not os.path.exists(kids):
            self.say_short("Sorry, kids mode is not installed on me." if lang != "fi" else "Anteeksi, lasten tilaa ei ole asennettu.", lang)
            return
        print("[Laurimate] Voice command -> starting Kids Mode (kids_fun.py init).")
        try:
            subprocess.Popen(["/usr/bin/python2.7", kids, "init"], cwd=LAURIMATE_DIR,
                             stdout=open(os.devnull, "w"), stderr=open(os.devnull, "w"),
                             close_fds=True, preexec_fn=getattr(os, "setsid", None))
        except Exception as e:
            print("[Laurimate] Kids mode start error: {}".format(e))

    def do_command(self, cmd, lang, transcript):
        """Executes a voice command safely (mic muted, tracker paused)."""
        self._cancel_idle_timer()
        if self.tracker:
            self.tracker.pause(30.0)
        caption = _cmd_phrase(cmd, lang) if cmd != "locked" else ""
        set_answer(self.tablet, transcript, caption, "ai")
        try:
            if cmd == "stop":
                self.say_short(caption, lang)
            elif cmd in ("turn_around", "spin", "turn_left", "turn_right", "face_me"):
                theta = {"turn_around": math.pi, "turn_left": math.pi / 2.0, "turn_right": -math.pi / 2.0}.get(cmd)
                if cmd == "face_me":
                    d = self.tracker.last_dir if (self.tracker and self.tracker.last_dir is not None and
                                                  time.time() - self.tracker.last_dir_time < 10.0) else 0.0
                    theta = d
                self.say_short(caption, lang)
                if cmd == "spin":
                    ok = self._turn_base(math.pi) and self._turn_base(math.pi)
                elif abs(theta) < 0.15:
                    ok = True
                    if self.tracker:
                        self.tracker.look(0.0)
                else:
                    ok = self._turn_base(theta)
                if not ok:
                    if self.tracker and cmd in ("turn_left", "turn_right", "face_me"):
                        self.tracker.look(_clamp(theta or 0.0, -0.85, 0.85))
                    if self._base_locked():
                        self.say_short(_cmd_phrase("locked", lang), lang)
                    else:
                        msg = "I couldn't turn safely because something is in the way." if lang != "fi" else "En voinut kääntyä turvallisesti, koska tiellä on este."
                        self.say_short(msg, lang)
                elif self.tracker:
                    self.tracker.last_dir = 0.0
                    self.tracker.last_dir_time = time.time()
                    self.tracker.look(0.0)
            elif cmd == "dance":
                self.say_short(caption, lang)
                self._dance()
            elif cmd == "wave":
                play_gesture_async(self.animation_player, GESTURE_WAVE)
                self.say_short(caption, lang)
                time.sleep(1.2)
            elif cmd == "bow":
                self.say_short(caption, lang)
                try:
                    self.animation_player.run("animations/Stand/Gestures/BowShort_1")
                except Exception:
                    pass
            elif cmd == "kids_mode":
                self.say_short(caption, lang)
                self._start_kids_mode(lang)
            remember_exchange(transcript, caption or cmd)
        finally:
            time.sleep(0.3)
            self.listener.set_muted(False)
            self.listener.end_speaking()
            if self.tracker:
                self.tracker.pending_body_dir = None
                self.tracker.paused_until = time.time() + 0.8
            self.session_active = True
            self._reset_idle_timer()

    # ---------------------------------------------------------------
    def run_loop(self):
        print("[Laurimate] Controller running. Listening for user speech...")
        noise_words = set(["for", "the", "a", "an", "to", "in", "of", "and", "or", "uh", "um", "oh", "hmm", "it", "is"])
        while self.running:
            try:
                wav_bytes = self.listener.utterance_queue.get(timeout=1.0)
            except Queue.Empty:
                continue
            try:
                self._handle_utterance(wav_bytes, noise_words)
            except Exception as e:
                print("[Laurimate] Turn error: {}".format(e))
            finally:
                # Never stay deaf after a problem (e.g. API timeout)
                if self.listener.state == STATE_MUTED:
                    self.listener.set_muted(False)

    def _handle_utterance(self, wav_bytes, noise_words):
        was_interrupt = self.last_interrupted
        self.last_interrupted = False

        transcript, lang = transcribe_audio_google(wav_bytes)
        if not transcript or transcript.lower().strip() in noise_words:
            print("[Laurimate] No meaningful speech detected ('{}').".format(transcript))
            set_no_speech(self.tablet)
            time.sleep(1.0)
            if not self.session_active:
                set_welcome(self.tablet)
            self.listener.set_muted(False)
            return

        cmd, extra = detect_voice_command(transcript, was_interrupt=was_interrupt)
        if was_interrupt and cmd is None and is_echo_of(transcript, self.last_spoken):
            print("[Laurimate] Ignoring echo of my own words: '{}'".format(transcript))
            self._on_barge_abort()
            self.listener.set_muted(False)
            return

        if cmd == "ask":
            print("[Laurimate] '{}' -> new question: '{}'".format(transcript, extra))
            transcript = extra
            cmd = None

        set_transcript(self.tablet, transcript)
        if cmd:
            print("[Laurimate] Voice command: {} ('{}')".format(cmd, transcript))
            self.do_command(cmd, lang, transcript)
            return

        answer, source = get_answer_for_question(transcript, lang)
        gesture = self.select_gesture(transcript)
        self.speak_and_show(transcript, answer, lang, source, gesture)


# ==================================================================
# Entrypoint
# ==================================================================

def _configure_calm_body(motion):
    """Stops autonomous wandering/drift so Pepper stays calm and only moves with purpose."""
    try:
        aw = ALProxy("ALBasicAwareness", PEPPER_IP, PEPPER_PORT)
        try:
            aw.setEnabled(False)
        except Exception:
            aw.stopAwareness()
        print("[Laurimate] Basic awareness off (no random head wandering).")
    except Exception as e:
        print("[Laurimate] Basic awareness note: {}".format(e))
    try:
        am = ALProxy("ALAutonomousMoves", PEPPER_IP, PEPPER_PORT)
        try:
            am.setBackgroundStrategy("none")
        except Exception:
            pass
        try:
            am.setExpressiveListeningEnabled(False)
        except Exception:
            pass
        print("[Laurimate] Autonomous background moves off.")
    except Exception as e:
        print("[Laurimate] Autonomous moves note: {}".format(e))
    try:
        motion.setBreathEnabled("Body", False)
    except Exception:
        pass
    try:
        motion.setIdlePostureEnabled("Body", False)
    except Exception:
        pass
    try:
        motion.setStiffnesses("Head", 1.0)
        motion.setAngles(["HeadYaw", "HeadPitch"], [0.0, HEAD_NEUTRAL_PITCH], 0.08)
    except Exception:
        pass


def main():
    global LaurimateAudioInstance

    print("==================================================")
    print(" Laurimate Campus Assistant - standalone on Pepper")
    print(" AI providers: {} | Groq key: {} | Gemini key: {}".format(
        ",".join(AI_PROVIDER_ORDER), "yes" if GROQ_API_KEY else "NO", "yes" if GEMINI_API_KEY else "NO"))
    print("==================================================")

    # 1. Start NAOqi broker
    broker = ALBroker("LaurimateBroker", "0.0.0.0", 0, PEPPER_IP, PEPPER_PORT)

    # 2. Motion wake-up
    motion = ALProxy("ALMotion", PEPPER_IP, PEPPER_PORT)
    try:
        motion.wakeUp()
        print("[Laurimate] Robot woken up - motors enabled.")
    except Exception as e:
        print("[Laurimate] Could not wake robot: {}".format(e))

    # 3. Disable AutonomousLife (prevents the screensaver from hiding the tablet UI)
    try:
        auto_life = ALProxy("ALAutonomousLife", PEPPER_IP, PEPPER_PORT)
        if auto_life.getState() != "disabled":
            auto_life.setState("disabled")
        print("[Laurimate] Autonomous life disabled.")
    except Exception as e:
        print("[Laurimate] Autonomous life note: {}".format(e))

    try:
        os.system("pkill -f '[s]tartapplaunchertablet.py' >/dev/null 2>&1")
    except Exception:
        pass

    try:
        motion.wakeUp()
        posture = ALProxy("ALRobotPosture", PEPPER_IP, PEPPER_PORT)
        posture.goToPosture("StandInit", 0.5)
    except Exception as e:
        print("[Laurimate] Posture note: {}".format(e))

    _configure_calm_body(motion)

    try:
        speaking_move = ALProxy("ALSpeakingMovement", PEPPER_IP, PEPPER_PORT)
        speaking_move.setEnabled(True)
        speaking_move.setMode("contextual")
        anim_speech_cfg = ALProxy("ALAnimatedSpeech", PEPPER_IP, PEPPER_PORT)
        anim_speech_cfg.setBodyLanguageModeFromStr("contextual")
        print("[Laurimate] Natural speaking gestures enabled.")
    except Exception as e:
        print("[Laurimate] Speaking movement note: {}".format(e))

    # 4. Tablet setup + Permanent Anti-Screensaver Heartbeat Watchdog (Port 8766)
    tablet = None
    try:
        import BaseHTTPServer
        tablet_state = {"last_ping": time.time()}

        class TabletPingHandler(BaseHTTPServer.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return
            def do_GET(self):
                tablet_state["last_ping"] = time.time()
                self.send_response(200)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write("OK")

        def _serve_ping():
            try:
                httpd = BaseHTTPServer.HTTPServer(("0.0.0.0", 8766), TabletPingHandler)
                httpd.serve_forever()
            except Exception:
                pass

        ping_th = threading.Thread(target=_serve_ping)
        ping_th.daemon = True
        ping_th.start()

        tablet = ALProxy("ALTabletService", PEPPER_IP, PEPPER_PORT)
        try:
            bm = ALProxy("ALBehaviorManager", PEPPER_IP, PEPPER_PORT)
            for bhv in bm.getDefaultBehaviors():
                try: bm.removeDefaultBehavior(bhv)
                except Exception: pass
            for bhv in bm.getRunningBehaviors():
                if "laurimate" not in bhv.lower():
                    try: bm.stopBehavior(bhv)
                    except Exception: pass
        except Exception:
            pass
        try:
            at = ALProxy("_ALAutonomousTablet", PEPPER_IP, PEPPER_PORT)
            at.setEnabled(False)
        except Exception:
            pass
        try:
            tablet.wakeUp()
            tablet._setPreventCommandScreenOff(True)
            tablet._stopAnimation()
        except Exception:
            pass
        url_with_cache_bust = "{}?t={}".format(TABLET_URL_BASE, int(time.time()))
        tablet.showWebview(url_with_cache_bust)
        tablet_state["last_ping"] = time.time()
        print("[Laurimate] Tablet active: {}".format(url_with_cache_bust))
        set_welcome(tablet)

        def _tablet_keepalive_watchdog():
            """Continuously locks WebView layer on top of Pepper's bubble screensaver without reloading."""
            while True:
                time.sleep(2.0)
                if os.path.exists("/tmp/laurimate_kids_webview_v6.flag"):
                    tablet_state["last_ping"] = time.time()
                    continue
                try:
                    # 0-arg showWebview() + _stopAnimation() keeps the webview layer in front
                    # of the OpenGL bubble screensaver with ZERO page reloads!
                    tablet._stopAnimation()
                    tablet.showWebview()
                except Exception:
                    pass
                if (time.time() - tablet_state["last_ping"]) > 6.5:
                    try:
                        try:
                            tablet.wakeUp()
                        except Exception:
                            pass
                        t_url = "{}?t={}".format(TABLET_URL_BASE, int(time.time()))
                        print("[Laurimate] Tablet heartbeat lost (screensaver/boot) -> Re-opening tablet UI...")
                        tablet.showWebview(t_url)
                        tablet_state["last_ping"] = time.time()
                        time.sleep(1.2)
                        set_welcome(tablet)
                    except Exception:
                        pass

        tb_thread = threading.Thread(target=_tablet_keepalive_watchdog)
        tb_thread.daemon = True
        tb_thread.start()
    except Exception as e:
        print("[Laurimate] Tablet note: {}".format(e))

    # 5. Audio listener
    LaurimateAudioInstance = SmoothAudioListener("LaurimateAudioInstance", tablet)
    LaurimateAudioInstance.start()

    # 6. Controller + speaker tracker
    controller = LaurimateController(tablet, LaurimateAudioInstance)
    memory = None
    try:
        memory = ALProxy("ALMemory", PEPPER_IP, PEPPER_PORT)
    except Exception:
        pass
    tracker = SpeakerTracker(motion, memory, LaurimateAudioInstance)
    controller.tracker = tracker
    tracker.start()

    # 7. Greeting
    play_gesture_async(controller.animation_player, GESTURE_WAVE)
    controller.say_short("Hello! I am Laurimate, your campus assistant. How can I help you?", "en")
    time.sleep(0.3)
    LaurimateAudioInstance.set_muted(False)
    LaurimateAudioInstance.end_speaking()
    set_welcome(tablet)

    print("[Laurimate] Listening. Ready for questions.")

    try:
        controller.run_loop()
    except KeyboardInterrupt:
        print("\n[Laurimate] Shutting down...")
    finally:
        controller.running = False
        tracker.stop()
        if LaurimateAudioInstance:
            LaurimateAudioInstance.stop()
        if tablet:
            try: tablet.hideWebview()
            except Exception: pass
        broker.shutdown()
        sys.exit(0)


if __name__ == "__main__":
    main()
