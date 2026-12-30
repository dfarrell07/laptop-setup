"""Where the sun and the moon are, computed: no request leaves the machine. Times are epoch seconds, angles degrees.

Low-precision series (Meeus, Astronomical Algorithms, chapters 25 and 47, the largest terms): the sun to about 0.01
degree and the moon to about 0.05, so a rise, set or phase is right to a few minutes. The widget tests check
them against the US Naval Observatory's times.
"""
import math

# Yearly meteor showers: the sun's longitude (J2000) at the peak and the radiant's declination, from the International
# Meteor Organization's calendar. The longitude and not a date: the date moves by a day between years.
SHOWERS = (('Quadrantid', 283.15, 49), ('Lyrid', 32.32, 34), ('Eta Aquariid', 45.5, -1), ('Perseid', 140.0, 58),
           ('Orionid', 208.0, 16), ('Leonid', 235.27, 22), ('Geminid', 262.2, 33), ('Ursid', 270.7, 76))
DAY = 86400


def sin(angle):
    return math.sin(math.radians(angle))


def cos(angle):
    return math.cos(math.radians(angle))


def turn(angle):
    """The angle between -180 and 180."""
    return (angle + 180) % 360 - 180


def days(at):
    """Since 2000-01-01 12:00 UTC."""
    return at / DAY - 10957.5


def sun(at):
    """Its ecliptic longitude and latitude."""
    d = days(at)
    g = 357.529 + 0.98560028 * d
    return (280.459 + 0.98564736 * d + 1.915 * sin(g) + 0.020 * sin(2 * g)) % 360, 0


def moon(at):
    """Its ecliptic longitude and latitude."""
    t = days(at) / 36525
    d, m = 297.8502 + 445267.11140 * t, 134.9634 + 477198.86751 * t  # its elongation from the sun and its anomaly
    s, f = 357.5291 + 35999.05029 * t, 93.2721 + 483202.01752 * t  # the sun's anomaly, and how far it is from its node
    longitude = (218.3164 + 481267.88123 * t + 6.2888 * sin(m) + 1.2740 * sin(2 * d - m) + 0.6583 * sin(2 * d)
                 + 0.2136 * sin(2 * m) - 0.1851 * sin(s) - 0.1143 * sin(2 * f) + 0.0588 * sin(2 * d - 2 * m)
                 + 0.0571 * sin(2 * d - s - m) + 0.0533 * sin(2 * d + m) + 0.0458 * sin(2 * d - s)
                 - 0.0409 * sin(s - m) - 0.0347 * sin(d) - 0.0304 * sin(s + m) + 0.0153 * sin(2 * d - 2 * f))
    latitude = (5.1281 * sin(f) + 0.2806 * sin(m + f) + 0.2777 * sin(m - f) + 0.1732 * sin(2 * d - f)
                + 0.0554 * sin(2 * d - m + f) + 0.0463 * sin(2 * d - m - f))
    return longitude % 360, latitude


def equatorial(body, at, lon):
    """Hour angle and declination in degrees."""
    longitude, latitude = body(at)
    d = days(at)
    tilt = 23.439 - 0.00000036 * d
    x = cos(latitude) * cos(longitude)
    y = cos(tilt) * cos(latitude) * sin(longitude) - sin(tilt) * sin(latitude)
    z = sin(tilt) * cos(latitude) * sin(longitude) + cos(tilt) * sin(latitude)
    ascension, declination = math.degrees(math.atan2(y, x)), math.degrees(math.asin(z))
    return 280.46062 + 360.98564737 * d + lon - ascension, declination


def noon_declination(at, lon):
    """The sun's declination when it crosses the meridian on this local solar day."""
    noon = (math.floor(at / DAY + lon / 360) + 0.5 - lon / 360) * DAY
    hour, _ = equatorial(sun, noon, lon)
    return equatorial(sun, noon - turn(hour) * DAY / 360, lon)[1]


def place(body, at, lat, lon):
    """(altitude, azimuth from north by east) of the sun or the moon."""
    hour, declination = equatorial(body, at, lon)
    altitude = math.degrees(math.asin(sin(lat) * sin(declination) + cos(lat) * cos(declination) * cos(hour)))
    azimuth = math.degrees(math.atan2(-cos(declination) * sin(hour),
                                      sin(declination) * cos(lat) - cos(declination) * sin(lat) * cos(hour)))
    if body is moon:  # near enough that it stands lower seen from here than from the Earth's center
        altitude -= 0.95 * cos(altitude)
    return altitude, azimuth % 360


def crossings(start, end, lat, lon, body=sun):
    """When the sun or the moon rises and sets between two times, as (time, whether it rises)."""
    def up(at):
        return place(body, at, lat, lon)[0] + 0.833  # the disc's upper edge, lifted by the air
    found, step = [], 600

    def search(low, high, left, right):
        # A short rise and set can share a step. Near the horizon the arc bends away from
        # its chord by less than 0.02 degrees in ten minutes, scaling with time squared.
        if (left > 0) == (right > 0) and min(abs(left), abs(right)) > 0.02 * ((high - low) / step) ** 2:
            return
        if high - low <= 5:
            if (left > 0) != (right > 0):
                found.append((high, right > 0))
            return
        middle = (low + high) / 2
        height = up(middle)
        search(low, middle, left, height)
        search(middle, high, height, right)

    low, left = start, up(start)
    while low < end:
        high = min(low + step, end)
        right = up(high)
        search(low, high, left, right)
        low, left = high, right
    return found


def phase(at):
    """How far the moon is ahead of the sun: 0 new, 90 first quarter, 180 full."""
    return (moon(at)[0] - sun(at)[0]) % 360


def lit(at):
    """The lit part of the moon's disc."""
    return (1 - cos(phase(at)) * cos(moon(at)[1])) / 2


def nearest_phase(angle, at):
    """The time nearest to at when the moon's phase is angle."""
    for _ in range(6):
        at += turn(angle - phase(at)) / 12.1907 * DAY
    return at


def limb(at, lat, lon):
    """Which way the moon's lit side faces, clockwise from up: toward the sun."""
    (high, azimuth), (sun_high, sun_azimuth) = place(moon, at, lat, lon), place(sun, at, lat, lon)
    apart = sun_azimuth - azimuth
    return math.degrees(math.atan2(sin(apart) * cos(sun_high),
                                   sin(sun_high) * cos(high) - cos(sun_high) * sin(high) * cos(apart))) % 360


def showers(at, lat):
    """The meteor showers that can be seen from this latitude, as (name, time of the peak nearest to at)."""
    found = []
    for name, longitude, declination in SHOWERS:
        if 90 - abs(lat - declination) > 10:  # how high its radiant gets
            peak = at
            for _ in range(4):
                now = sun(peak)[0] - 0.013970 * days(peak) / 365.25  # to J2000
                peak += turn(longitude - now) / 0.98565 * DAY
            found.append((name, peak))
    return found
