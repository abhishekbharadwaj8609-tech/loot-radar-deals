"""One public service area per run. PIN names adapted from GeoNames India
https://download.geonames.org/export/zip/ (CC BY 4.0). Coordinates are
approximate locality centres. Delivery coverage varies by provider.
"""
import os
import sys
from datetime import datetime, timedelta, timezone

# Bengaluru keeps the original scanner configuration and databases.
AREAS = [
    ("Bengaluru", "560034", None, None),
    ("New Delhi", "110001", 28.6328, 77.2197),
    ("Mumbai", "400050", 19.0596, 72.8295),
    ("Hyderabad", "500081", 17.4483, 78.3915),
    ("Chennai", "600017", 13.0418, 80.2341),
    ("Kolkata", "700019", 22.529, 88.368),
    ("Pune", "411001", 18.521, 73.878),
    ("Ahmedabad", "380015", 23.032, 72.525),
    ("Jaipur", "302001", 26.9196, 75.8078),
    ("Lucknow", "226010", 26.854, 81.000),
    ("Chandigarh", "160017", 30.7301, 76.7815),
    ("Indore", "452001", 22.717, 75.871),
    ("Noida", "201301", 28.572, 77.327),
    ("Gurugram", "122001", 28.477, 77.053),
    ("Kochi", "682020", 9.965, 76.299),
    ("Guwahati", "781005", 26.153, 91.785),
    ("Bhubaneswar", "751001", 20.271, 85.841),
    ("Nagpur", "440010", 21.136, 79.064),
    ("Surat", "395007", 21.174, 72.793),
    ("Patna", "800001", 25.607, 85.13),
    ("Coimbatore", "641001", 10.995, 76.955),
    ("Visakhapatnam", "530003", 17.718, 83.318),
    ("Bhopal", "462011", 23.233, 77.435),
    ("Dehradun", "248001", 30.324, 78.041),
]


def settings(platform, now, manual=False):
    if platform not in ("flipkart", "zepto"):
        raise ValueError("Only location-selectable scanners can rotate")
    if platform == "flipkart":
        # Open from 06:00 through 00:29. Midnight belongs to the previous day.
        shifted = now - timedelta(hours=6)
        index = shifted.toordinal() * 37 + shifted.hour * 2 + shifted.minute // 30
        prefix = "FK"
    else:
        # 12 two-hour windows daily. Shift each pair of days so cities
        # previously assigned an overnight slot also get daytime scans.
        day = now.toordinal()
        index = day * 12 + now.hour // 2 + (day // 2) * 5
        prefix = "ZP"
    city, pin, lat, lon = AREAS[0 if manual else index % len(AREAS)]
    filename = f"{platform}-{pin}.db" if lat else f"{platform}.db"
    env = {"DEAL_CITY": city, "CITY_DB": filename, f"{prefix}_DB_PATH": "data/" + filename}
    if lat is not None:
        if platform == "flipkart":
            env.update(FK_LAT=str(lat), FK_LON=str(lon), FK_PINCODE=pin,
                       FK_USE_BROWSER="true", FLIPKART_COOKIE="")
        else:
            env.update(ZP_PINCODE=pin, ZP_SESSION="")
    return env


if __name__ == "__main__":
    now = datetime.now(timezone(timedelta(hours=5, minutes=30)))
    config = settings(sys.argv[1], now, bool(os.getenv("ONLY")))
    with open(os.environ["GITHUB_ENV"], "a", encoding="utf8") as out:
        for key, value in config.items():
            print(f"{key}={value}", file=out)
    print("Scan city:", config["DEAL_CITY"])
