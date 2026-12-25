"""The province of a Dutch postcode.

Source: Statistics Netherlands (CBS), licence CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/):

- "Buurt, wijk en gemeente 2025 voor postcode huisnummer": the municipality of every address on 1 August 2025
  (https://www.cbs.nl/nl-nl/maatwerk/2025/38/buurt-wijk-en-gemeente-2025-voor-postcode-huisnummer)
- "Gebieden in Nederland 2025", table 86059NED: the province of every municipality

Adapted: the 8 million addresses are reduced to ranges of the four digits. Two digits are not enough, because
30 of the 90 two-digit areas are in more than one province. Four digits are: only 9354 crosses a border, with
1 of its 1,083 addresses. A number without addresses belongs to the province around it. Where two provinces
meet, such a number is in no range, and its province is unknown.
"""

from bisect import bisect_right

from verenigingen.utils.postal_code_patterns import nl_numeric_part

PROVINCES = (
    "Drenthe",
    "Flevoland",
    "Fryslân",
    "Gelderland",
    "Groningen",
    "Limburg",
    "Noord-Brabant",
    "Noord-Holland",
    "Overijssel",
    "Utrecht",
    "Zeeland",
    "Zuid-Holland",
)
ABROAD = "Abroad"
UNKNOWN_POSTCODE = "Unknown postcode"

# First and last postcode, both included
PROVINCE_RANGES = (
    (1011, 1277, "Noord-Holland"),
    (1309, 1364, "Flevoland"),
    (1381, 1384, "Noord-Holland"),
    (1391, 1393, "Utrecht"),
    (1394, 1394, "Noord-Holland"),
    (1396, 1396, "Utrecht"),
    (1398, 1424, "Noord-Holland"),
    (1426, 1427, "Utrecht"),
    (1428, 1428, "Zuid-Holland"),
    (1431, 2158, "Noord-Holland"),
    (2159, 2163, "Zuid-Holland"),
    (2165, 2165, "Noord-Holland"),
    (2171, 3381, "Zuid-Holland"),
    (3401, 3464, "Utrecht"),
    (3465, 3466, "Zuid-Holland"),
    (3467, 3621, "Utrecht"),
    (3625, 3625, "Noord-Holland"),
    (3626, 3648, "Utrecht"),
    (3651, 3653, "Zuid-Holland"),
    (3701, 3769, "Utrecht"),
    (3771, 3785, "Gelderland"),
    (3791, 3791, "Utrecht"),
    (3792, 3794, "Gelderland"),
    (3811, 3836, "Utrecht"),
    (3841, 3888, "Gelderland"),
    (3891, 3899, "Flevoland"),
    (3901, 3922, "Utrecht"),
    (3925, 3925, "Gelderland"),
    (3927, 3999, "Utrecht"),
    (4001, 4119, "Gelderland"),
    (4121, 4145, "Utrecht"),
    (4147, 4161, "Gelderland"),
    (4163, 4163, "Utrecht"),
    (4171, 4197, "Gelderland"),
    (4201, 4209, "Zuid-Holland"),
    (4211, 4212, "Gelderland"),
    (4213, 4213, "Zuid-Holland"),
    (4214, 4214, "Gelderland"),
    (4221, 4225, "Zuid-Holland"),
    (4231, 4235, "Utrecht"),
    (4241, 4241, "Zuid-Holland"),
    (4243, 4247, "Utrecht"),
    (4251, 4288, "Noord-Brabant"),
    (4301, 4589, "Zeeland"),
    (4611, 4671, "Noord-Brabant"),
    (4675, 4675, "Zeeland"),
    (4681, 4681, "Noord-Brabant"),
    (4691, 4698, "Zeeland"),
    (4701, 5298, "Noord-Brabant"),
    (5301, 5335, "Gelderland"),
    (5341, 5764, "Noord-Brabant"),
    (5766, 5817, "Limburg"),
    (5821, 5846, "Noord-Brabant"),
    (5851, 6019, "Limburg"),
    (6021, 6029, "Noord-Brabant"),
    (6031, 6471, "Limburg"),
    (6511, 6582, "Gelderland"),
    (6584, 6599, "Limburg"),
    (6601, 7399, "Gelderland"),
    (7411, 7437, "Overijssel"),
    (7439, 7439, "Gelderland"),
    (7441, 7702, "Overijssel"),
    (7705, 7705, "Drenthe"),
    (7707, 7739, "Overijssel"),
    (7741, 7766, "Drenthe"),
    (7771, 7798, "Overijssel"),
    (7811, 7944, "Drenthe"),
    (7946, 7946, "Overijssel"),
    (7948, 7949, "Drenthe"),
    (7951, 7955, "Overijssel"),
    (7957, 7991, "Drenthe"),
    (8011, 8045, "Overijssel"),
    (8051, 8052, "Gelderland"),
    (8055, 8066, "Overijssel"),
    (8071, 8097, "Gelderland"),
    (8101, 8154, "Overijssel"),
    (8161, 8194, "Gelderland"),
    (8196, 8198, "Overijssel"),
    (8211, 8256, "Flevoland"),
    (8261, 8294, "Overijssel"),
    (8301, 8323, "Flevoland"),
    (8325, 8347, "Overijssel"),
    (8351, 8351, "Drenthe"),
    (8355, 8378, "Overijssel"),
    (8381, 8387, "Drenthe"),
    (8388, 8435, "Fryslân"),
    (8437, 8439, "Drenthe"),
    (8441, 9299, "Fryslân"),
    (9301, 9343, "Drenthe"),
    (9351, 9367, "Groningen"),
    (9401, 9475, "Drenthe"),
    (9479, 9479, "Groningen"),
    (9481, 9497, "Drenthe"),
    (9501, 9503, "Groningen"),
    (9511, 9537, "Drenthe"),
    (9541, 9563, "Groningen"),
    (9564, 9564, "Drenthe"),
    (9566, 9566, "Groningen"),
    (9571, 9574, "Drenthe"),
    (9581, 9651, "Groningen"),
    (9654, 9659, "Drenthe"),
    (9661, 9747, "Groningen"),
    (9749, 9749, "Drenthe"),
    (9751, 9756, "Groningen"),
    (9761, 9766, "Drenthe"),
    (9771, 9845, "Groningen"),
    (9851, 9853, "Fryslân"),
    (9861, 9866, "Groningen"),
    (9871, 9873, "Fryslân"),
    (9881, 9999, "Groningen"),
)


def region_of(postcode, country):
    """The province of an address, or ABROAD, or UNKNOWN_POSTCODE. Without a country it counts as Dutch."""
    if country and country != "Netherlands":
        return ABROAD
    digits = nl_numeric_part(postcode)
    if digits:
        number = int(digits)
        index = bisect_right(PROVINCE_RANGES, number, key=lambda row: row[0]) - 1
        if index >= 0 and number <= PROVINCE_RANGES[index][1]:
            return PROVINCE_RANGES[index][2]
    return UNKNOWN_POSTCODE
