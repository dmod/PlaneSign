import logging
import math
import os
import random
import re
import time
from collections import OrderedDict
from datetime import datetime
from os.path import exists

import datasources
import network
import requests
import shared_config
from bs4 import BeautifulSoup
from modes import DisplayMode, planesign_mode_handler
from PIL import Image
from requests.adapters import HTTPAdapter
from rgbmatrix import graphics
from urllib3.util.retry import Retry
from utilities import KM_2_MI, direction_lookup, fix_black, get_distance, lookup_country_code, reverse_geocode

USSR_CUTOFF = datetime(1991, 10, 26).date()
SATELLITE_NAME_COUNTRY_PREFIXES = {
    "USA": (
        "AEROCUBE ",
        "COMSTAR",
        "DIRECTV",
        "DMSP ",
        "DOVE ",
        "ECHOSTAR",
        "ESSA ",
        "EXPLORER",
        "FLOCK",
        "GALAXY",
        "GLOBAL-",
        "GLOBALSTAR",
        "GOES ",
        "HAWK-",
        "INTELSAT",
        "IRIDIUM",
        "KUIPER",
        "LANDSAT",
        "LEASAT ",
        "LEMUR 2",
        "LES ",
        "NAVSTAR",
        "NOAA",
        "OPS ",
        "ORBCOMM",
        "PRAETORIAN",
        "SATCOM",
        "SDA",
        "SECOR ",
        "SPACEBEE-",
        "STARLINK",
        "TIROS ",
        "USA",
        "WESTFORD NEEDLES",
    ),
    "RUS": ("COSMOS", "EKRAN", "EXPRESS", "GONETS", "GORIZONT", "KANOPUS", "MOLNIYA", "METEOR", "NADEZHDA", "OKEAN ", "RADIO ", "RADUGA", "RASSVET", "SITRO-", "YUZGU"),
    "CHN": ("BEIDOU", "CENTISPACE", "CHINASAT", "FENGYUN", "GAOFEN", "GEESAT", "HJS-", "HULIANWANG", "JILIN", "QIANFAN", "SINOSAT", "SHIYAN", "TIANHUI", "TIANLIAN", "TIANMU", "TIANQI", "TIANZHOU", "YAOGAN", "YUNHAI"),
    "GBR": ("INMARSAT", "O3B", "ONEWEB", "SKYNET "),
    "EU": ("EUTE", "GALILEO", "METEOSAT"),
    "IND": ("GSAT ", "GSAT-", "INSAT ", "IRNSS", "IRS "),
    "FRA": ("BRO-", "DIADEME", "KINEIS", "SPOT ", "TELECOM "),
    "ITA": ("ION SCV", "IRIDE-", "PICO-", "UNISAT"),
    "SAU": ("SAUDISAT", "SAUDICOMSAT"),
    "TUR": ("CONNECTA", "TURKSAT"),
    "CAN": ("ANIK ", "GHGSAT"),
    "AUS": ("OPTUS", "SKYKRAFT"),
    "ARG": ("NUSAT"),
    "CHE": ("ASTROCAST"),
    "LUX": ("ASTRA", "SES "),
    "FIN": ("ICEYE"),
    "NZL": ("SPACEBEENZ"),
    "POL": ("STORK"),
    "ISR": ("TEVEL"),
    "BRA": ("FLORIPASAT")


}
DEBRIS_NAME_MARKERS = (" DEB", " R/B", " AKM", " ABM", "OBJECT ", "OBJECT-", "INTERSTAGE")
ISS_FLAGS_WITHOUT_BLACK_FIX = {"EYE", "HUT", "IMAG", "NEMO", "NPL", "NUKE", "OCEAN", "states/OH", "PIRATE", "RADIO", "REEF", "TRASH", "TRENCH", "TRIANG", "UNKNOWN"}


def _country_from_satellite_name(sat_name, launch_date):
    for code, prefixes in SATELLITE_NAME_COUNTRY_PREFIXES.items():
        if sat_name.startswith(prefixes):
            if code == "RUS" and datetime.strptime(launch_date, "%Y-%m-%d").date() < USSR_CUTOFF:
                return "USR"
            return code
    return None


def _is_trackable_satellite(satellite, hide_starlink):
    name = satellite["satname"]
    return name != "OBJECT" and not any(marker in name for marker in DEBRIS_NAME_MARKERS) and not (hide_starlink and "STARLINK" in name)


class Star:
    def __init__(self, sign, x, y, period=None, minbright=None):
        self.x = x
        self.y = y
        if period is None:
            self.period = random.randint(15, 50)
        else:
            self.period = period
        self.phase = random.randint(1, self.period)
        if minbright is None:
            self.minbright = 0.1 + random.random() * 0.1
        else:
            self.minbright = minbright
        self.maxbright = random.randint(100, 150)
        self.dir = random.randint(0, 1) * 2 - 1
        self.sign = sign

    def draw(self):
        if self.phase + self.dir > self.period or self.phase + self.dir < 0:
            self.dir *= -1
        self.phase += self.dir

        c = round(max(self.minbright, (self.phase / self.period)) * self.maxbright)
        self.sign.canvas.SetPixel(self.x, self.y, c, c, c)


def get_country_code(rawname, date):

    fullcode = ""

    for country in rawname.split("/"):
        country = country.strip().upper()

        if country == "EU" or country.find("ESA") != -1 or country.find("(EUTE)") != -1 or country.find("(EUME)") != -1:
            code = "EU"
        elif country == "USR" or country.find("USSR") != -1 or country.find("(CIS)") != -1:
            if datetime.strptime(date, "%Y-%m-%d").date() < USSR_CUTOFF:
                code = "USR"
            else:
                code = "RUS"
        elif country.find("(ITSO)") != -1 or country.find("(ASRA)") != -1:
            code = "USA"
        elif country.find("(PRC)") != -1:
            code = "CHN"
        elif country.find("INMARSAT") != -1 or country.find("(NICO)") != -1:
            code = "GBR"
        elif country == "UN" or country == "MULTINATIONAL" or country.find("(ISS)") != -1 or country.find("(AB)") != -1 or country.find("(RASC)") != -1:
            code = "UN"
        elif country.find("(SES)") != -1:
            code = "LUX"
        elif country == "NATO" or country.find("(NATO)") != -1:
            code = "NATO"
        elif country.find("(SWTZ)") != -1:
            code = "CHE"
        elif country.find("TÜRKIYE") != -1:
            code = "TUR"
        elif country.find("(ASIASAT)") != -1:
            code = "HKG"
        elif country.find("(ISRO)") != -1:
            code = "IND"
        else:
            code = lookup_country_code(country) or "UNKNOWN"

        if code == "UNKNOWN":
            for paren in re.finditer(r"\((.*?)\)", country):
                code = lookup_country_code(paren.group(1)) or "UNKNOWN"
                if code != "UNKNOWN":
                    break

        if code != "UNKNOWN":
            fullcode += f"{code}/"

    return fullcode.rstrip("/")


def gen_flag(code):

    image = None

    if code.find("/") != -1:
        countries = code.split("/")
        llmask = Image.open(f"{shared_config.icons_dir}/flags/MASK_LL.png").convert("RGBA")
        cmask = Image.open(f"{shared_config.icons_dir}/flags/MASK_C.png").convert("RGBA")

        if len(countries) == 2:
            try:
                image = Image.open(f"{shared_config.icons_dir}/flags/{countries[1]}.png").convert("RGBA").resize((13, 9), Image.BICUBIC).convert("RGB")
                foreground = Image.open(f"{shared_config.icons_dir}/flags/{countries[0]}.png").convert("RGBA").resize((13, 9), Image.BICUBIC).convert("RGB")
                image.paste(foreground, (0, 0), llmask)

            except Exception:
                pass

        elif len(countries) == 3:
            try:
                image = Image.open(f"{shared_config.icons_dir}/flags/{countries[2]}.png").convert("RGBA").resize((13, 9), Image.BICUBIC).convert("RGB")
                foreground = Image.open(f"{shared_config.icons_dir}/flags/{countries[1]}.png").convert("RGBA").resize((13, 9), Image.BICUBIC).convert("RGB")
                center = Image.open(f"{shared_config.icons_dir}/flags/{countries[0]}.png").convert("RGBA").resize((13, 9), Image.BICUBIC).convert("RGB")

                image.paste(foreground, (0, 0), llmask)
                image.paste(center, (0, 0), cmask)

            except Exception:
                pass

        elif len(countries) > 3:
            image = Image.open(f"{shared_config.icons_dir}/flags/UN.png").convert("RGBA")

    else:
        try:
            image = Image.open(f"{shared_config.icons_dir}/flags/{code}.png").convert("RGBA")
        except Exception:
            pass

    return image


def get_flag(selected, satellite_by_norad, satellite_by_cospar, flag_cache):
    cache_key = (selected["satid"], selected["intDesignator"], selected["launchDate"], selected["satname"])
    image = flag_cache.get(cache_key)
    if image is not None:
        flag_cache.move_to_end(cache_key)
        return image

    image = None

    code = ""

    if satellite_by_norad or satellite_by_cospar:
        sat_name = selected["satname"]

        # Search by NORAD ID
        sat = satellite_by_norad.get(selected["satid"])
        if sat is None:
            # Fallback search by COSPAR ID
            sat = satellite_by_cospar.get(selected["intDesignator"])

        if sat is not None:
            code = get_country_code(sat["country"], selected["launchDate"])

        # can't find in static file lookup, apply known cases
        else:
            code = _country_from_satellite_name(sat_name, selected["launchDate"]) or ""

        # Still can't find country: go scrape country from website.
        if not code:
            try:
                response = network.get("N2YO", f"https://www.n2yo.com/satellite/?s={selected['satid']}", timeout=2)
            except Exception:
                response = None

            if response and response.status_code == requests.codes.ok:
                soup = BeautifulSoup(response.content, "html.parser")
                info = soup.find("div", {"id": "satinfo"})
                source = info.find("b", string="Source") if info else None
                country_text = source.next_sibling if source else None
                if isinstance(country_text, str):
                    fullcountry = country_text[2:].strip()
                    code = get_country_code(fullcountry, selected["launchDate"])
                    if code:
                        logging.info(f"Found country for satellite: {sat_name}\t{selected['satid']}\t{selected['intDesignator']}\t{code}")
                        with open(f"{shared_config.datafiles_dir}/satsup.txt", "a+") as suppliment_satfile:
                            suppliment_satfile.write(f"{sat_name}\t{selected['satid']}\t{selected['intDesignator']}\t{code}\n")
                        satellite = {"COSPAR": selected["intDesignator"], "NORAD": selected["satid"], "country": code}
                        satellite_by_norad[satellite["NORAD"]] = satellite
                        satellite_by_cospar[satellite["COSPAR"]] = satellite
                    else:
                        logging.warning(f"Couldn't find country for satellite: {sat_name}\t{selected['satid']}\t{selected['intDesignator']} from {fullcountry}")
                else:
                    logging.warning("Couldn't parse country for satellite %s (%s) from N2YO", sat_name, selected["satid"])

        # Try to find or generate flag from country code
        image = gen_flag(code)

    if image is None:
        image = Image.open(f"{shared_config.icons_dir}/flags/UNKNOWN.png").convert("RGB")
    elif code != "NPL":
        image = fix_black(image)
    elif code == "NPL":
        bg = Image.new("RGB", image.size, (0, 0, 0))
        bg.paste(image, (0, 0), image)
        image = bg.convert("RGB")

    w, h = image.size

    if round(9 * w / h) < 13:
        image = image.resize((round(9 * w / h), 9), Image.BICUBIC)
    else:
        image = image.resize((13, 9), Image.BICUBIC)

    flag_cache[cache_key] = image
    if len(flag_cache) > 256:
        flag_cache.popitem(last=False)
    return image


def _get_iss_flag(code, flag_cache):
    image = flag_cache.get(code)
    if image is not None:
        flag_cache.move_to_end(code)
        return image

    try:
        image = Image.open(f"{shared_config.icons_dir}/flags/{code}.png").convert("RGBA")
        if code not in ISS_FLAGS_WITHOUT_BLACK_FIX:
            image = fix_black(image)
        elif code == "NPL" or code == "states/OH":
            bg = Image.new("RGB", image.size, (0, 0, 0))
            bg.paste(image, (0, 0), image)
            image = bg.convert("RGB")
    except Exception:
        logging.warning("Couldn't find flag for: %s", code)
        image = Image.open(f"{shared_config.icons_dir}/flags/UNKNOWN.png").convert("RGBA")

    width, height = image.size
    if round(10 * width / height) < 15:
        image = image.resize((round(10 * width / height), 10), Image.BICUBIC)
    else:
        image = image.resize((15, 10), Image.BICUBIC)

    flag_cache[code] = image
    if len(flag_cache) > 64:
        flag_cache.popitem(last=False)
    return image


@planesign_mode_handler(DisplayMode.SATELLITE)
def satellites(sign):

    sign.canvas.Clear()

    image = Image.open(f"{shared_config.icons_dir}/galaxy.png")
    sign.canvas.SetImage(image.convert("RGB"), 0, 0)

    # Check if N2YO API key is configured
    if not shared_config.CONF.get("N2YO_API_KEY"):
        msg = "No N2YO API key!"
        logging.error("N2YO API key is not configured. Satellite mode will not function.")
        for i in range(-1, 2):
            for j in range(-1, 2):
                graphics.DrawText(sign.canvas, sign.fontbig, 3 + i, 28 + j, graphics.Color(0, 0, 0), msg)
        graphics.DrawText(sign.canvas, sign.fontbig, 3, 28, graphics.Color(180, 100, 180), msg)
        sign.canvas = sign.matrix.SwapOnVSync(sign.canvas)
        return sign.wait_loop(-1)
    else:
        msg = "Loading..."
        for i in range(-1, 2):
            for j in range(-1, 2):
                graphics.DrawText(sign.canvas, sign.fontbig, 3 + i, 28 + j, graphics.Color(0, 0, 0), msg)
        graphics.DrawText(sign.canvas, sign.fontbig, 3, 28, graphics.Color(180, 100, 180), msg)
        sign.canvas = sign.matrix.SwapOnVSync(sign.canvas)

    sign.canvas.Clear()

    satellite_data = []
    try:
        datasources.ensure("satdat.txt")
    except requests.HTTPError as e:
        logging.warning("Can't download static satellite data: %s", e)

    try:
        with open(f"{shared_config.datafiles_dir}/satdat.txt", encoding="windows-1252", errors="replace") as f:
            lines = f.readlines()[1:]
            nline = 0
            for line in lines:
                nline += 1
                if nline == 1:
                    continue
                parts = line.strip().split("\t")
                if len(parts) > 25:
                    country = parts[2]
                    cospar = parts[24]
                    norad = int(parts[25])
                    satellite_data.append({"COSPAR": cospar, "NORAD": norad, "country": country})
        if exists(f"{shared_config.datafiles_dir}/satsup.txt"):
            with open(f"{shared_config.datafiles_dir}/satsup.txt", "r") as f:
                lines = f.readlines()
                for line in lines:
                    parts = line.split("\t")
                    if len(parts) > 3:
                        norad = int(parts[1])
                        cospar = parts[2]
                        country = parts[3]
                        satellite_data.append({"COSPAR": cospar, "NORAD": norad, "country": country})
        else:
            with open(f"{shared_config.datafiles_dir}/satsup.txt", "w+") as f:
                pass
            os.chmod(f"{shared_config.datafiles_dir}/satsup.txt", 0o666)

    except Exception:
        logging.exception("Can't read static satellite data")

    satellite_by_norad = {}
    satellite_by_cospar = {}
    for satellite in satellite_data:
        satellite_by_norad.setdefault(satellite["NORAD"], satellite)
        satellite_by_cospar.setdefault(satellite["COSPAR"], satellite)

    elevation = 0
    with requests.Session() as s:
        s.mount("https://", HTTPAdapter(max_retries=Retry(total=5, backoff_factor=0.5, respect_retry_after_header=False)))
        try:
            response = network.get("Open-Elevation", f"https://api.open-elevation.com/api/v1/lookup?locations={shared_config.CONF['SENSOR_LAT']},{shared_config.CONF['SENSOR_LON']}", session=s, timeout=1)

            if response.status_code == requests.codes.ok:
                data = response.json()
                elevation = data["results"][0]["elevation"]
                logging.info(f"Got elevation as {elevation}m")
            else:
                logging.warning(f"Could not get elevation data, using {elevation}m")
        except Exception:
            logging.warning(f"Could not get elevation data... using {elevation}m")

    satsite = "https://api.n2yo.com/rest/v1/satellite"

    polltime = None
    closest = None
    lowest = None
    multiplier = 1.0
    above_pollperiod = 40  # seconds - Limit 100/hour -> 36s/call
    iss_pollperiod = 270  # seconds - Limit 1000/hour but each call gets us 300 seconds worth of data
    geo_pollperiod = 5  # seconds - Don't do too much geometry crunching
    maxmultiplier = 1200 / above_pollperiod  # 20 minutes

    above_rate_limit_per_hour = 100
    above_max_trans_per_sec = above_rate_limit_per_hour / 3600

    iss_polltime = None
    iss_flyby_polltime = None
    iss_pos = None
    iss_flyby = None
    iss_dist = None
    iss_alt = None
    iss_vel = None
    # iss_dir = None
    geotime = None
    prev_address = None
    prev_code = None
    formatted_address = "Unknown"
    code = "UNKNOWN"
    prev_datatime = None
    delta = None
    prev_trans = None
    trans = None

    blip_count = 0

    iss_image = Image.open(f"{shared_config.icons_dir}/ISS.png").convert("RGB")

    stars = []
    stars.append(Star(sign, 100, 14))
    stars.append(Star(sign, 110, 17))
    stars.append(Star(sign, 117, 13))
    stars.append(Star(sign, 102, 21))
    stars.append(Star(sign, 116, 28))
    stars.append(Star(sign, 124, 25))
    stars.append(Star(sign, 105, 30))
    stars.append(Star(sign, 123, 31))
    stars.append(Star(sign, 120, 20))

    stars.append(Star(sign, random.randint(41, 46), random.randint(9, 17), random.randint(50, 150), 0))
    stars.append(Star(sign, random.randint(41, 51), random.randint(18, 24), random.randint(50, 150), 0))
    stars.append(Star(sign, random.randint(94, 99), random.randint(9, 24), random.randint(50, 150), 0))
    stars.append(Star(sign, random.randint(28, 64), random.randint(0, 3), random.randint(50, 150), 0))
    stars.append(Star(sign, random.randint(28, 64), random.randint(0, 3), random.randint(50, 150), 0))
    stars.append(Star(sign, random.randint(65, 110), random.randint(0, 3), random.randint(50, 150), 0))
    stars.append(Star(sign, random.randint(65, 110), random.randint(0, 3), random.randint(50, 150), 0))
    stars.append(Star(sign, random.randint(28, 36), random.randint(0, 11), random.randint(50, 150), 0))

    stars.append(Star(sign, random.randint(112, 127), random.randint(0, 12), random.randint(50, 150), 0))
    stars.append(Star(sign, random.randint(112, 127), random.randint(0, 12), random.randint(50, 150), 0))

    flag_cache = OrderedDict()
    iss_flag_cache = OrderedDict()

    while shared_config.shared_mode.value == DisplayMode.SATELLITE.value:
        if shared_config.shared_satellite_mode.value == 1:
            t = time.perf_counter()

            if polltime == None or (t - polltime) > (above_pollperiod * multiplier):
                with requests.Session() as s:
                    # Few connect retries, so an outage reaches the OFFLINE screen in seconds rather than minutes.
                    s.mount("https://", HTTPAdapter(max_retries=Retry(total=10, connect=2, status_forcelist=[408, 429, 500, 502, 503, 504, 520, 522, 524], backoff_factor=1.0, respect_retry_after_header=True)))
                    response = network.get("N2YO", satsite + f"/above/{shared_config.CONF['SENSOR_LAT']}/{shared_config.CONF['SENSOR_LON']}/{elevation}/45/0/&apiKey={shared_config.CONF['N2YO_API_KEY']}", session=s, timeout=(10, 30))

                    if response.status_code == requests.codes.ok:
                        try:
                            data = response.json()
                        except Exception:
                            data = None
                    else:
                        data = None

                    # Slow down requests as we approach limit
                    if data is None:
                        # No data returned - back off a bit
                        multiplier = 5.0
                        logging.warning("No satellite 'above' data returned")

                    elif data and "info" not in data:
                        # No info returned (rate limit reached)
                        multiplier = 10.0
                        logging.warning("No satellite 'above' info returned - rate limit reached?")

                    elif data and isinstance(data.get("info"), dict) and isinstance(data["info"].get("transactionscount"), int) and data["info"]["transactionscount"] >= 0:
                        if prev_datatime is not None:
                            delta = t - prev_datatime
                        prev_datatime = t

                        prev_trans = trans
                        trans = data["info"]["transactionscount"]
                        # logging.info(f"Transaction count: {trans}, Time: {t}")

                        multiplier = 1.0
                        if delta is not None and prev_trans is not None:
                            rate = (trans - prev_trans) / delta
                            if rate > above_max_trans_per_sec:
                                multiplier = rate / above_max_trans_per_sec
                                # logging.info(f"Multiplier: {multiplier}")
                    else:
                        # Data returned but no transaction info - hope we're good!
                        multiplier = 1.0
                        logging.warning("No satellite 'above' transaction info returned")

                    multiplier = min(multiplier, maxmultiplier)

                    polltime = t

                    if data and "above" in data:
                        sensor_location = (float(shared_config.CONF["SENSOR_LAT"]), float(shared_config.CONF["SENSOR_LON"]))
                        hide_starlink = shared_config.CONF["HIDE_STARLINK"].lower() == "true"
                        above = []
                        for item in data["above"]:
                            if _is_trackable_satellite(item, hide_starlink):
                                satellite = dict(item)
                                satellite["dist"] = get_distance((item["satlat"], item["satlng"]), sensor_location)
                                above.append(satellite)

                        if above:
                            closest = min(above, key=lambda satellite: satellite["dist"])
                            lowest = min(above, key=lambda satellite: satellite["satalt"])
                            dupeflag = closest == lowest
                            if dupeflag:
                                alternatives = [satellite for satellite in above if satellite is not closest]
                                if alternatives:
                                    lowest = random.choice(alternatives)
                        else:
                            closest = None
                            lowest = None
                            dupeflag = False

                        close_name = closest["satname"]
                        if close_name.find("STARLINK") != -1:
                            close_name = close_name.replace("-", "").replace(" ", "")
                        elif close_name.find("SPACE STATION") == 0 or close_name.find("ISS") == 0:
                            close_name = "ISS"
                        pindex = close_name.find(" (")
                        if pindex != -1 and len(close_name) > 12:
                            clean_close_name = close_name[:pindex]
                        else:
                            clean_close_name = close_name

                        low_name = lowest["satname"]
                        if low_name.find("STARLINK") != -1:
                            low_name = low_name.replace("-", "").replace(" ", "")
                        elif low_name.find("SPACE STATION") == 0 or low_name.find("ISS") == 0:
                            low_name = "ISS"
                        pindex = low_name.find(" (")
                        if pindex != -1 and len(low_name) > 12:
                            clean_low_name = low_name[:pindex]
                        else:
                            clean_low_name = low_name

            if closest:
                graphics.DrawText(sign.canvas, sign.font57, 1, 7, graphics.Color(20, 200, 20), clean_close_name[:12])
                if len(clean_close_name) > 12:
                    for x in range(61, 63):
                        sign.canvas.SetPixel(x, 6, 100, 100, 100)
                graphics.DrawText(sign.canvas, sign.font57, 0, 15, graphics.Color(200, 10, 10), datetime.strptime(closest["launchDate"], "%Y-%m-%d").strftime("%b"))
                graphics.DrawText(sign.canvas, sign.font57, 16, 15, graphics.Color(200, 10, 10), datetime.strptime(closest["launchDate"], "%Y-%m-%d").strftime("%d"))
                graphics.DrawText(sign.canvas, sign.font57, 29, 15, graphics.Color(200, 10, 10), datetime.strptime(closest["launchDate"], "%Y-%m-%d").strftime("%Y"))

                sign.canvas.SetPixel(26, 14, 200, 10, 10)
                sign.canvas.SetPixel(25, 15, 200, 10, 10)

                flag = get_flag(closest, satellite_by_norad, satellite_by_cospar, flag_cache)
                w, _ = flag.size
                sign.canvas.SetImage(flag, round(55.5 - w / 2), 8)

                graphics.DrawText(sign.canvas, sign.font57, 1, 24, graphics.Color(60, 60, 160), "Dst:")
                for x in range(1, 15):
                    sign.canvas.SetPixel(x, 24, 110, 90, 0)
                if closest["dist"] < 100:
                    graphics.DrawText(sign.canvas, sign.font57, 1, 32, graphics.Color(60, 60, 160), "{:.1f}".format(closest["dist"]))
                else:
                    graphics.DrawText(sign.canvas, sign.font57, 1, 32, graphics.Color(60, 60, 160), "{:.0f}".format(closest["dist"]))

                graphics.DrawText(sign.canvas, sign.font57, 22, 24, graphics.Color(20, 160, 60), "Dir:")
                close_dir = direction_lookup((closest["satlat"], closest["satlng"]), (float(shared_config.CONF["SENSOR_LAT"]), float(shared_config.CONF["SENSOR_LON"])))
                if len(close_dir) == 1:
                    graphics.DrawText(sign.canvas, sign.font57, 27, 32, graphics.Color(20, 160, 60), close_dir)
                else:
                    graphics.DrawText(sign.canvas, sign.font57, 25, 32, graphics.Color(20, 160, 60), close_dir)

                graphics.DrawText(sign.canvas, sign.font57, 43, 24, graphics.Color(160, 160, 200), "Alt:")
                if dupeflag:
                    for x in range(43, 57):
                        sign.canvas.SetPixel(x, 24, 110, 90, 0)
                close_alt = closest["satalt"] * KM_2_MI
                if close_alt < 10000:
                    graphics.DrawText(sign.canvas, sign.font57, 43, 32, graphics.Color(160, 160, 200), f"{close_alt:.0f}")
                else:
                    graphics.DrawText(sign.canvas, sign.font57, 43, 32, graphics.Color(160, 160, 200), str(round(close_alt / 1000)) + "k")

            # divider
            for y in range(32):
                sign.canvas.SetPixel(63, y, 0, 0, 100)

            if lowest:
                graphics.DrawText(sign.canvas, sign.font57, 66, 7, graphics.Color(20, 200, 20), clean_low_name[:12])
                if len(clean_low_name) > 12:
                    for x in range(126, 128):
                        sign.canvas.SetPixel(x, 6, 100, 100, 100)
                graphics.DrawText(sign.canvas, sign.font57, 65, 15, graphics.Color(200, 10, 10), datetime.strptime(lowest["launchDate"], "%Y-%m-%d").strftime("%b"))
                graphics.DrawText(sign.canvas, sign.font57, 81, 15, graphics.Color(200, 10, 10), datetime.strptime(lowest["launchDate"], "%Y-%m-%d").strftime("%d"))
                graphics.DrawText(sign.canvas, sign.font57, 94, 15, graphics.Color(200, 10, 10), datetime.strptime(lowest["launchDate"], "%Y-%m-%d").strftime("%Y"))

                sign.canvas.SetPixel(91, 14, 200, 10, 10)
                sign.canvas.SetPixel(90, 15, 200, 10, 10)

                flag = get_flag(lowest, satellite_by_norad, satellite_by_cospar, flag_cache)
                w, _ = flag.size
                sign.canvas.SetImage(flag, round(120.5 - w / 2), 8)

                graphics.DrawText(sign.canvas, sign.font57, 66, 24, graphics.Color(60, 60, 160), "Dst:")
                for x in range(1, 15):
                    sign.canvas.SetPixel(x, 24, 110, 90, 0)
                if lowest["dist"] < 100:
                    graphics.DrawText(sign.canvas, sign.font57, 66, 32, graphics.Color(60, 60, 160), "{:.1f}".format(lowest["dist"]))
                else:
                    graphics.DrawText(sign.canvas, sign.font57, 66, 32, graphics.Color(60, 60, 160), "{:.0f}".format(lowest["dist"]))

                graphics.DrawText(sign.canvas, sign.font57, 87, 24, graphics.Color(20, 160, 60), "Dir:")
                low_dir = direction_lookup((lowest["satlat"], lowest["satlng"]), (float(shared_config.CONF["SENSOR_LAT"]), float(shared_config.CONF["SENSOR_LON"])))
                if len(low_dir) == 1:
                    graphics.DrawText(sign.canvas, sign.font57, 92, 32, graphics.Color(20, 160, 60), low_dir)
                else:
                    graphics.DrawText(sign.canvas, sign.font57, 90, 32, graphics.Color(20, 160, 60), low_dir)

                graphics.DrawText(sign.canvas, sign.font57, 108, 24, graphics.Color(160, 160, 200), "Alt:")
                if not dupeflag:
                    for x in range(108, 122):
                        sign.canvas.SetPixel(x, 24, 110, 90, 0)
                low_alt = lowest["satalt"] * KM_2_MI
                if low_alt < 10000:
                    graphics.DrawText(sign.canvas, sign.font57, 108, 32, graphics.Color(160, 160, 200), f"{low_alt:.0f}")
                else:
                    graphics.DrawText(sign.canvas, sign.font57, 108, 32, graphics.Color(160, 160, 200), str(round(low_alt / 1000)) + "k")

        # ISS data
        else:
            if iss_polltime is None or (time.perf_counter() - iss_polltime) > iss_pollperiod:
                iss_pos = None
                with requests.Session() as s:
                    s.mount("https://", HTTPAdapter(max_retries=Retry(total=5, connect=2, backoff_factor=0.5)))
                    response = network.get("N2YO", satsite + f"/positions/25544/{shared_config.CONF['SENSOR_LAT']}/{shared_config.CONF['SENSOR_LON']}/{elevation}/300/&apiKey={shared_config.CONF['N2YO_API_KEY']}", session=s)

                    if response.status_code == requests.codes.ok:
                        try:
                            data = response.json()
                            iss_polltime = time.perf_counter()
                        except Exception:
                            logging.exception(f"ISS Position request error: {response.text}")
                            data = None
                    else:
                        data = None

                if data and "positions" in data:
                    iss_pos = data["positions"]

            if iss_flyby is None:
                iss_flyby_pollperiod = 3600  # 1 hour
            else:
                iss_flyby_pollperiod = 86400  # 24 hrs
            if iss_flyby_polltime is None or (time.perf_counter() - iss_flyby_polltime) > iss_flyby_pollperiod:
                iss_flyby = None
                iss_pass_error_flag = False
                with requests.Session() as s:
                    s.mount("https://", HTTPAdapter(max_retries=Retry(total=5, connect=2, backoff_factor=1.0)))
                    iss_response = network.get("N2YO", satsite + f"/visualpasses/25544/{shared_config.CONF['SENSOR_LAT']}/{shared_config.CONF['SENSOR_LON']}/{elevation}/10/180/&apiKey={shared_config.CONF['N2YO_API_KEY']}", session=s)

                    if iss_response.status_code == requests.codes.ok:
                        try:
                            iss_data = iss_response.json()
                            iss_flyby_polltime = time.perf_counter()
                        except Exception:
                            logging.exception(f"ISS Visual Passes request error: {iss_response.text}")
                            iss_data = None
                            iss_pass_error_flag = True
                    else:
                        iss_data = None

                if iss_data and "info" in iss_data and "passes" in iss_data and "passescount" in iss_data["info"] and iss_data["info"]["passescount"] > 0:
                    iss_flyby = iss_data["passes"]

            overhead_flag = 0
            now = time.time()
            if iss_flyby:
                for flyby in iss_flyby:
                    if flyby["startUTC"] <= now < flyby["endUTC"]:
                        overhead_flag = 1
                        break
                    if flyby["startUTC"] > now:
                        break
                if flyby["endUTC"] < now:
                    iss_flyby = None

            pos = None
            if iss_pos:
                for candidate in iss_pos:
                    if candidate["timestamp"] > now:
                        break
                    pos = candidate

            if pos:
                if geotime is None or time.perf_counter() - geotime > geo_pollperiod:  # limit how often we check location
                    geotime = time.perf_counter()

                    # Perform reverse geocoding
                    formatted_address, code = reverse_geocode(pos["satlatitude"], pos["satlongitude"])

                    if (formatted_address == "Unknown" or code == "UNKNOWN") and prev_address and prev_code:
                        formatted_address = prev_address
                        code = prev_code
                        logging.debug(f"Using previous valid location data: {prev_address} ({prev_code})")

                    if formatted_address and code:
                        prev_address = formatted_address
                        prev_code = code

                iss_dist = get_distance((pos["satlatitude"], pos["satlongitude"]), (float(shared_config.CONF["SENSOR_LAT"]), float(shared_config.CONF["SENSOR_LON"])))
                iss_alt = pos["sataltitude"] * KM_2_MI
                iss_vel = math.sqrt(398600 / (6371.009 + pos["sataltitude"])) * KM_2_MI

            else:
                logging.error("No satellite position data found")
                iss_dist = None
                iss_alt = None
                iss_vel = None

            sign.canvas.SetImage(iss_image, 99, 11)

            for s in stars:
                s.draw()

            if code:
                image = _get_iss_flag(code, iss_flag_cache)
                sign.canvas.SetImage(image.convert("RGB"), 128 - image.width, 0)

            # If over Null Island, draw random noise for flag
            if code and code == "IMAG":
                for x in range(15):
                    for y in range(10):
                        r = random.randint(0, 255)
                        sign.canvas.SetPixel(113 + x, y, r, r, r)

            # Grey name background
            for x in range(25):
                for y in range(11):
                    sign.canvas.SetPixel(x, y, 5, 5, 5)

            # Name framing
            for x in range(25):
                sign.canvas.SetPixel(x, 10, 25, 25, 25)
            for y in range(11):
                sign.canvas.SetPixel(25, y, 25, 25, 25)

            graphics.DrawText(sign.canvas, sign.fontreallybig, -1, 10, graphics.Color(20, 20, 200), "I")
            graphics.DrawText(sign.canvas, sign.fontreallybig, 7, 10, graphics.Color(20, 20, 200), "SS")

            # draw country name which ISS is currently above
            formatted_address = formatted_address[:17]
            graphics.DrawText(sign.canvas, sign.font57, max(27, round(68 - len(formatted_address) * 2.5)), 8, graphics.Color(200, 10, 10), formatted_address)

            # distance from ISS to planesign (along great circle arc in miles)
            graphics.DrawText(sign.canvas, sign.font57, 1, 18, graphics.Color(60, 60, 160), "Dst:")
            if iss_dist:
                if iss_dist < 100:
                    graphics.DrawText(sign.canvas, sign.font57, 21, 18, graphics.Color(60, 60, 160), f"{iss_dist:.1f}")
                elif iss_dist >= 10000:
                    graphics.DrawText(sign.canvas, sign.font57, 21, 18, graphics.Color(60, 60, 160), str(round(iss_dist / 1000)) + "k")
                else:
                    graphics.DrawText(sign.canvas, sign.font57, 21, 18, graphics.Color(60, 60, 160), f"{iss_dist:.0f}")

            # speed of ISS (miles/sec)
            graphics.DrawText(sign.canvas, sign.font57, 1, 25, graphics.Color(20, 160, 60), "Vel:")
            if iss_vel:
                graphics.DrawText(sign.canvas, sign.font57, 21, 25, graphics.Color(20, 160, 60), f"{iss_vel:.2f}")

            # altitude of ISS (miles)
            graphics.DrawText(sign.canvas, sign.font57, 1, 32, graphics.Color(160, 160, 200), "Alt:")
            if iss_alt:
                graphics.DrawText(sign.canvas, sign.font57, 21, 32, graphics.Color(160, 160, 200), f"{iss_alt:.0f}")

            if iss_flyby:
                s = round(flyby["startUTC"] - now)
                hours = s // 3600
                s = s - (hours * 3600)
                minutes = s // 60
                seconds = s - (minutes * 60)
                flyby_time = f"{int(hours):02}:{int(minutes):02}:{int(seconds):02}"

                # draw countdown time until next visual pass
                if overhead_flag:
                    graphics.DrawText(sign.canvas, sign.font57, 49, 16, graphics.Color(246, 242, 116), "Overhead")
                elif int(hours) >= 48:
                    days = hours // 24
                    text = str(days) + " Days"
                    graphics.DrawText(sign.canvas, sign.font57, 69 - round(len(text) * 2.5), 16, graphics.Color(246, 242, 116), text)
                else:
                    graphics.DrawText(sign.canvas, sign.font57, 49, 16, graphics.Color(246, 242, 116), flyby_time)

                startdir = flyby["startAzCompass"]
                maxdir = flyby["maxAzCompass"]
                enddir = flyby["endAzCompass"]

                # draw max elevation degrees (above horizon)
                graphics.DrawText(sign.canvas, sign.font57, 64, 24, graphics.Color(220, 180, 90), "°")
                graphics.DrawText(sign.canvas, sign.font57, 55, 24, graphics.Color(220, 180, 90), "{:.0f}".format(flyby["maxEl"]))
                graphics.DrawText(sign.canvas, sign.font57, 70, 24, graphics.Color(220, 180, 90), f"{maxdir}")

                # draw the visual pass brightness star indicator - linearly scales size/brightness of indicator star to pass mag.
                mx = 88
                my = 21
                mag = flyby["mag"]

                b0 = -70 * mag + 80
                b1 = -60 * mag
                b11 = -40 * mag - 40
                b2 = -20 * mag - 40

                if b0 < 0:
                    b0 = 0
                elif b0 > 255:
                    b0 = 255

                if b1 < 0:
                    b1 = 0
                elif b1 > 255:
                    b1 = 255

                if b11 < 0:
                    b11 = 0
                elif b11 > 255:
                    b11 = 255

                if b2 < 0:
                    b2 = 0
                elif b2 > 255:
                    b2 = 255

                sign.canvas.SetPixel(mx, my - 1, b1, b1, b1)
                sign.canvas.SetPixel(mx - 1, my, b1, b1, b1)
                sign.canvas.SetPixel(mx, my, b0, b0, b0)
                sign.canvas.SetPixel(mx + 1, my, b1, b1, b1)
                sign.canvas.SetPixel(mx, my + 1, b1, b1, b1)
                sign.canvas.SetPixel(mx, my - 2, b2, b2, b2)
                sign.canvas.SetPixel(mx - 2, my, b2, b2, b2)
                sign.canvas.SetPixel(mx + 2, my, b2, b2, b2)
                sign.canvas.SetPixel(mx, my + 2, b2, b2, b2)
                sign.canvas.SetPixel(mx + 1, my + 1, b11, b11, b11)
                sign.canvas.SetPixel(mx - 1, my - 1, b11, b11, b11)
                sign.canvas.SetPixel(mx - 1, my + 1, b11, b11, b11)
                sign.canvas.SetPixel(mx + 1, my - 1, b11, b11, b11)

                # draw start/end directions
                if overhead_flag:
                    dir_color = graphics.Color(246, 242, 116)
                else:
                    dir_color = graphics.Color(142, 140, 68)

                graphics.DrawText(sign.canvas, sign.font57, 47 - (len(startdir) - 1) * 5, 32, dir_color, startdir)
                graphics.DrawText(sign.canvas, sign.font57, 85, 32, dir_color, enddir)

                # draw overhead progress tracker bar
                left_bar = 52
                right_bar = 83
                line_y = 28

                if overhead_flag:
                    val = 255
                else:
                    val = 153

                for y in range(line_y - 2, line_y + 3):
                    sign.canvas.SetPixel(left_bar, y, val, val, val)
                    sign.canvas.SetPixel(right_bar, y, val, val, val)
                for x in range(left_bar + 1, right_bar):
                    sign.canvas.SetPixel(x, line_y, val, val, val)

                # overhead tracker indicator blip marker
                if overhead_flag:
                    blip_loc = left_bar + round((right_bar - left_bar) * (now - flyby["startUTC"]) / (flyby["endUTC"] - flyby["startUTC"]))
                    if blip_count >= 0 and blip_count < 5:
                        sign.canvas.SetPixel(blip_loc, line_y, 255, 0, 0)
                    elif blip_count >= 5 and blip_count < 10:
                        for x in range(blip_loc - 1, blip_loc + 2):
                            for y in range(line_y - 1, line_y + 2):
                                sign.canvas.SetPixel(x, y, 255, 0, 0)
                        sign.canvas.SetPixel(blip_loc, line_y, 255, 255, 255)
                    elif blip_count >= 10 and blip_count < 17:
                        sign.canvas.SetPixel(blip_loc, line_y, 255, 0, 0)
                    blip_count += 1
                    if blip_count == 17:
                        blip_count = 0
            else:
                # No visual passes found
                graphics.DrawText(sign.canvas, sign.font57, 46, 18, graphics.Color(246, 242, 116), "Next Flyby")
                if iss_pass_error_flag:  # error getting data from api
                    graphics.DrawText(sign.canvas, sign.font57, 51, 26, graphics.Color(246, 242, 116), "Unknown")
                else:  # no visual passes found in next 10 days
                    graphics.DrawText(sign.canvas, sign.font57, 51, 26, graphics.Color(246, 242, 116), "10+ Days")

        sign.canvas = sign.matrix.SwapOnVSync(sign.canvas)
        sign.canvas.Clear()

        breakout = sign.wait_loop(0.1)

        if breakout:
            return
