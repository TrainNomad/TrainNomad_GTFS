"""
Compile les GTFS (SNCF, Eurostar, Renfe, European Sleeper, SNCB, ...) en un fichier binaire unique `network.bin`
chargé tel quel en RAM par le moteur de routage Go (dossier Europe/).

Pipeline :
  1. Téléchargement des GTFS (cache local dans feeds/)
  2. Dédoublonnage des gares + regroupement par ville : base des gares TrainNomad (referentiel/gares.csv,
     villes.csv, codes.csv) ; stations.csv (UIC, uic8_sncf, renfe_id) pour les opérateurs qui n'y sont pas encore
  3. Horaires : calendriers -> bitsets de jours, heures en minutes locales de l'agence
     (le moteur convertit en UTC avec le fuseau de l'agence -> Eurostar/Londres corrects)
  4. Regroupement des trajets en "routes" RAPTOR (même suite d'arrêts, sans dépassement)
  5. Correspondances : même gare (temps de changement), à pied (< 1 km), même ville (métro/RER)
  6. Écriture de network.bin + network.bin.gz

Usage : python build_network.py [--refresh]
"""
import argparse
import gzip
import json
import logging
import math
import os
import re
import shutil
import struct
import subprocess
import time
import unicodedata
import zipfile
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FEEDS_DIR = os.path.join(BASE_DIR, "feeds")
OPERATORS_FILE = os.path.join(BASE_DIR, "operators.json")
STATIONS_CSV = os.path.join(BASE_DIR, "stations.csv")
# gares absentes de stations.csv, ajoutées depuis OpenStreetMap (GERMANY/osm_lookup.py)
STATIONS_EXTRA_CSV = os.path.join(BASE_DIR, "stations_extra.csv")
# base des gares TrainNomad : gares.csv, villes.csv, codes.csv (referentiel/fusion.py)
REFERENTIEL_DIR = os.path.join(BASE_DIR, "referentiel")
OUT_BIN = os.path.join(BASE_DIR, "network.bin")
OUT_GZ = OUT_BIN + ".gz"
REPORT_PATH = os.path.join(BASE_DIR, "harmonization_report.json")

FORMAT_VERSION = 1
BORDER_JOIN_TZ_MAX_MIN = 45 # ... frontière avec changement d'heure (Hongrie - Roumanie : 20 à 40 minutes à Lőkösháza)
BORDER_JOIN_MAX_MIN = 15    # train coupé entre deux flux : arrêt à la frontière (changement de locomotive...)
OVERLAP_JOIN_TOL_MIN = 3     # train publié en morceaux qui se chevauchent : mêmes gares à 3 minutes près
OVERLAP_JOIN_MIN_STOPS = 2   # ... sur au moins deux gares consécutives
RECOLLAGES_PATH = os.path.join(BASE_DIR, "recollages_report.json")
NDAYS = 128                 # jours couverts par les bitsets (2 mots de 64 bits)
DAYS_BEFORE = 1             # la fenêtre commence la veille (trains de nuit en cours)
FEED_MAX_AGE_H = 6          # réutilise un GTFS téléchargé depuis moins de 6 h

MIN_CHANGE = 10             # minutes de correspondance dans la même gare
HUB_CHANGE = 15             # ... dans les grandes gares
HUB_DAILY_DEPARTURES = 150  # seuil "grande gare" (départs moyens par jour)
WALK_MAX_KM = 1.0           # correspondance à pied entre deux gares proches
CITY_MAX_KM = 20.0          # correspondance en transport urbain dans la même ville
CITY_TRANSFER_MAX = 90      # plafond (minutes) d'une traversée de ville

NO_PICKUP = 1
NO_DROPOFF = 2

# Opérateurs dont les trajets déjà fournis par un flux chargé avant (même numéro, mêmes horaires
# sur tous leurs arrêts, mêmes jours) sont écartés : trains transfrontaliers SNCB présents dans le
# GTFS SNCF (TER Lille - Courtrai, Maubeuge - Charleroi...).
# De même pour les trains internationaux du flux néerlandais (ICE, EuroCity, Nightjet, trains belges).
# et pour les trains Milan - Tessin de Trenord, présents dans le flux suisse.
# ÖBB : trains internationaux (EuroCity, Nightjet, ICE) des flux suisse et italien.
# Tchéquie : railjet Prague - Vienne, trains vers České Velenice et Bratislava, déjà dans le flux ÖBB.
# Pologne : trains Prague - Cracovie / Varsovie et Leo Express, RegioJet déjà dans le flux tchèque.
# Slovaquie : trains vers Prague, Vienne, Budapest et la Pologne déjà dans les flux tchèque, ÖBB et polonais.
# Hongrie : trains vers Vienne, Bratislava et Prague déjà dans les flux ÖBB et slovaque (coupés à la frontière).
# Croatie, Slovénie : flux nationaux sans les gares étrangères ; la partie croate ou slovène des trains
# internationaux (Zagreb - Ljubljana, Budapest, Villach, Graz), publiés en entier par ÖBB et MÁV, est écartée.
# Les numéros sont comparés sur leurs chiffres : "EC 163" (flux suisse et autrichien) = "163" (flux néerlandais).
# Serbie, Monténégro : Bar - Belgrade publié par Srbija Voz et ŽPCG sous le même numéro ; Subotica - Szeged par MÁV.
DEDUP_AGAINST_EARLIER = {"SNCB", "NS", "TRENORD", "OBB", "CD", "PKP", "ZSSK", "MAV", "HZPP", "SRBIJAVOZ", "ZPCG",
                         "SZ", "CFL", "CFR"}
# Roumanie : trains de Budapest et Vienne publiés en entier par MÁV, à l'heure de Budapest. Même numéro, mêmes gares,
# horaires égaux au décalage des fuseaux près (à TZ_TIME_TOLERANCE minutes, TZ_MISSING_STOPS arrêts absents au plus).
TZ_TIME_TOLERANCE = 10
TZ_MISSING_STOPS = 3
# Flux sans numéro de train (Allemagne) : même dédoublonnage, mais en comparant gares et horaires
# (à TIME_TOLERANCE minutes près). Le numéro du trajet déjà connu est repris.
DEDUP_BY_TIMES = {"DB", "DB_REGIO", "FLIXTRAIN", "SJ"}
TIME_TOLERANCE = 2

# Horaires estimés : un flux qui s'arrête avant la fin de la fenêtre (PKP et DB ne publient que 30 jours,
# ÖBB et ZSSK une année d'horaire qui finit au changement de décembre) est prolongé en répétant, pour chaque
# jour de la semaine, le dernier jour ordinaire connu (au moins PROLONGER_RATIO fois le nombre médian de
# trajets de ce jour de la semaine sur la période connue : ni jour férié ni fin de flux incomplète). Ces jours
# sont marqués estimés (section trip.est) ; un vrai horaire publié par un autre flux les remplace.
# Flux saisonniers exclus : ils s'arrêtent parce que le service s'arrête.
PROLONGER_EXCLUS = {"TRAVELSKI", "BRITTANY_FERRIES", "IRISH_FERRIES", "TRANSMANCHE"}
PROLONGER_RATIO = 0.85
PROLONGER_MIN_DAYS = 14     # flux connu sur moins de jours : pas assez pour en déduire une semaine type

SNCF_TYPES = {
    "Train TER": "SNCF TER",
    "Car TER": "SNCF Car TER",
    "TGV INOUI": "SNCF TGV INOUI",
    "OUIGO": "SNCF OUIGO",
    "INTERCITES": "SNCF Intercités",
    "INTERCITES de nuit": "SNCF Intercités de nuit",
    # Trains franco-allemands 95xx (Paris - Francfort / Stuttgart / Munich, Francfort - Marseille) :
    # le GTFS SNCF les classe tous "ICE", qu'ils soient assurés en TGV INOUI ou en ICE
    "ICE": "DB SNCF en coopération",
    "Lyria": "SNCF TGV Lyria",
    "TramTrain": "SNCF Tram-train",
    "Car à réservation": "SNCF Car",
    "Navette": "SNCF Navette",
    "Train": "SNCF Train",
}

# TER : marque de la région de la ligne ("SNCF TER NOMAD"), d'après la région de ses gares
# (referentiel/regions_ter.csv, referentiel/build_regions_ter.py). L'Île-de-France ne compte pas (Paris - Caen :
# Normandie). Ligne sans région nette (Lyon - Marseille, Valence - Briançon...) : « SNCF TER » sans marque.
TER_MARQUES = {
    "NOR": "NOMAD", "BRE": "BreizhGo", "PDL": "Aléop", "CVL": "Rémi", "NAQ": "Nouvelle-Aquitaine", "OCC": "liO",
    "PAC": "ZOU!", "ARA": "Auvergne-Rhône-Alpes", "BFC": "Mobigo", "GES": "Fluo", "HDF": "Hauts-de-France",
}
TER_PART_MIN = 0.65         # part des arrêts de la ligne dans une même région
TER_VOISINE_MAX_KM = 40     # arrêt de car sans gare : région de la gare la plus proche
# Rennes - Nantes, publié par les deux régions : par Vitré, Laval et Angers c'est Aléop, en direct par Redon et
# Guipry c'est BreizhGo. (gares desservies, marque), la première règle qui convient l'emporte.
TER_LIAISONS = [
    ({"87471003", "87481002", "87478404"}, "Aléop"),    # Rennes, Nantes, Laval
    ({"87471003", "87481002"}, "BreizhGo"),             # Rennes, Nantes
]

RENFE_TYPES = {
    "AVE": "Renfe AVE",
    "AVE INT": "Renfe AVE International",
    "AVLO": "Renfe Avlo",
    "ALVIA": "Renfe Alvia",
    "INTERCITY": "Renfe Intercity",
    "EUROMED": "Renfe Euromed",
    "MD": "Renfe Media Distancia",
    "REGIONAL": "Renfe Regional",
    "REG.EXP.": "Renfe Regional Exprés",
    "PROXIMDAD": "Renfe Proximidad",
    "AVANT": "Renfe Avant",
    "AVANT EXP": "Renfe Avant Exprés",
    "TRENCELTA": "Renfe Tren Celta",
}

# route_short_name du GTFS Trenitalia (PublicCode des Line NeTEx) -> type affiché
TRENITALIA_TYPES = {
    "FR": "Trenitalia Frecciarossa",
    "FA": "Trenitalia Frecciargento",
    "FB": "Trenitalia Frecciabianca",
    "FL": "Trenitalia FrecciaLink",
    "IC": "Trenitalia Intercity",
    "ICN": "Trenitalia Intercity Notte",
    "EC": "Trenitalia EuroCity",
    "EN": "Trenitalia EuroNight",
    "EXP": "Trenitalia Espresso",
    "RV": "Trenitalia Regionale Veloce",
    "REG": "Trenitalia Regionale",
    "MET": "Trenitalia Metropolitano",
    "SFM": "Trenitalia SFM",
    "BUS": "Trenitalia Bus",
}

# route_short_name du GTFS Italo -> type affiché
ITALO_TYPES = {}

# route_short_name du GTFS CP (Portugal) -> type affiché
CP_TYPES = {
    "AP": "CP Alfa Pendular",
    "IC": "CP Intercidades",
    "IR": "CP InterRegional",
    "R": "CP Regional",
    "U": "CP Urbano",
    "S": "CP Suburbano",
}

# route_short_name du GTFS Ouigo España -> type affiché
OUIGO_ES_TYPES = {
    "OUIGO": "Ouigo España",
}

# route_short_name du GTFS Suisse (SBB/CFF/FFS) -> type affiché
SWISS_TYPES = {
    # Grands acteurs - SBB S-Bahn
    "S": "SBB S-Bahn",
    "S1": "SBB S-Bahn",
    "S2": "SBB S-Bahn",
    "S3": "SBB S-Bahn",
    "S4": "SBB S-Bahn",
    "S5": "SBB S-Bahn",
    "S6": "SBB S-Bahn",
    "S7": "SBB S-Bahn",
    "S8": "SBB S-Bahn",
    "S9": "SBB S-Bahn",
    "S10": "SBB S-Bahn",
    "S11": "SBB S-Bahn",
    "S12": "SBB S-Bahn",
    "S13": "SBB S-Bahn",
    "S14": "SBB S-Bahn",
    "S15": "SBB S-Bahn",
    "S16": "SBB S-Bahn",
    "S17": "SBB S-Bahn",
    "S19": "SBB S-Bahn",
    "S20": "SBB S-Bahn",
    "S21": "SBB S-Bahn",
    "S22": "SBB S-Bahn",
    "S23": "SBB S-Bahn",
    "S24": "SBB S-Bahn",
    "S25": "SBB S-Bahn",
    "S26": "SBB S-Bahn",
    "S27": "SBB S-Bahn",
    "S28": "SBB S-Bahn",
    "S29": "SBB S-Bahn",
    "S30": "SBB S-Bahn",
    "S31": "SBB S-Bahn",
    "S32": "SBB S-Bahn",
    "S33": "SBB S-Bahn",
    "S35": "SBB S-Bahn",
    "S36": "SBB S-Bahn",
    "S37": "SBB S-Bahn",
    "S40": "SBB S-Bahn",
    "S41": "SBB S-Bahn",
    "R": "Swiss Regional",
    "RE": "Swiss RegioExpress",
    "IR": "Swiss RegioExpress",
    "IR13": "Swiss RegioExpress",
    "IR15": "Swiss RegioExpress",
    "IR16": "Swiss RegioExpress",
    "IR17": "Swiss RegioExpress",
    "IR26": "Swiss RegioExpress",
    "IR27": "Swiss RegioExpress",
    "IR35": "Swiss RegioExpress",
    "IR36": "Swiss RegioExpress",
    "IR37": "Swiss RegioExpress",
    "IR38": "Swiss RegioExpress",
    "IR46": "Swiss RegioExpress",
    "IR55": "Swiss RegioExpress",
    "IR56": "Swiss RegioExpress",
    "IR57": "Swiss RegioExpress",
    "IR65": "Swiss RegioExpress",
    "IR66": "Swiss RegioExpress",
    "IR70": "Swiss RegioExpress",
    "IR75": "Swiss RegioExpress",
    "IR90": "Swiss RegioExpress",
    "IR95": "Swiss RegioExpress",
    "TER": "Swiss TER",
    "IC": "SBB InterCity",
    "IC1": "SBB InterCity",
    "IC2": "SBB InterCity",
    "IC3": "SBB InterCity",
    "IC5": "SBB InterCity",
    "IC6": "SBB InterCity",
    "IC8": "SBB InterCity",
    "IC9": "SBB InterCity",
    "IC21": "SBB InterCity",
    "IC24": "SBB InterCity",
    "IC51": "SBB InterCity",
    "IC55": "SBB InterCity",
    "IC61": "SBB InterCity",
    "IC81": "SBB InterCity",
    "EC": "SBB EuroCity",
    "ICE": "SBB ICE",
    # Trains touristiques/montagne
    "CC": "Swiss Chemins de fer",
    "PE": "Swiss Chemin de fer",
    "RB": "Swiss Chemin de fer",
    "RJX": "SBB RailJet",
    "NJ": "SBB Night Jet",
    # Autres
    "TGV": "SBB TGV Thalys",
    "SN": "Swiss Chemin de fer",
    "EXT": "Swiss Train",
}

# GTFS grandes lignes allemand (gtfs.de) : type = marque de l'opérateur (agency_name) + catégorie
# (1er mot de route_short_name, ex. "ICE 82" -> ICE). Ex. "DB ICE", "ÖBB Railjet", "PKP EuroCity".
DB_BRANDS = {
    "DB Fernverkehr AG": "DB", "DB Fernverkehr (Codesharing)": "DB", "ÖBB": "ÖBB", "SBB": "SBB",
    "Nederlandse Spoorwegen": "NS", "PKP Intercity": "PKP", "Ceske Drahy": "ČD", "MAV": "MÁV",
    "HZZP": "HŽPP", "ZSSK": "ZSSK", "Dänische Staatsbahnen": "DSB", "SNCF": "SNCF",
    "BahnTouristikExpress": "BahnTouristikExpress",
}
DB_CATEGORIES = {
    "ICE": "ICE", "IC": "Intercity", "EC": "EuroCity", "ECE": "EuroCity-Express", "EN": "EuroNight",
    "RJ": "Railjet", "RJX": "Railjet Xpress", "NJ": "Nightjet", "TGV": "TGV",
}

# GTFS ÖBB (AUSTRIA/ingest_at_gtfs.py) : trip_short_name = catégorie + numéro ("RJ 658") ;
# type affiché = marque + produit ("ÖBB Railjet", "ÖBB Cityjet Xpress"), comme les flux allemands.
# Catégories tchèques des trains vers České Velenice et Bratislava : Os, Sp, R.
OBB_CATEGORIES = {
    **DB_CATEGORIES, "IR": "InterRegio", "D": "Schnellzug", "CJX": "Cityjet Xpress", "REX": "Regionalexpress",
    "R": "Regionalzug", "RB": "Regionalbahn", "ER": "Regionalzug", "OS": "Regionalzug", "SP": "Regionalzug",
    "RR": "Schnellzug",
}
# agency_name -> marque ; le City Airport Train (Wien Mitte - aéroport) garde son nom seul
OBB_BRANDS = {"OEBB Personenverkehr AG Kundenservice": "ÖBB", "Montafonerbahn AG": "Montafonerbahn"}

# GTFS régional allemand (gtfs.de) : catégorie = lettres de la ligne ("S5" -> S, "RE1" -> RE). Le flux
# contient aussi des trains grandes lignes et de nuit des compagnies voisines (Railjet, Nightjet...).
DB_REGIO_TYPES = {
    "RE": "Regional-Express", "RB": "Regionalbahn", "S": "S-Bahn", "IRE": "Interregio-Express",
    "MEX": "Metropolexpress", "RS": "Regio-S-Bahn", "FEX": "Flughafen-Express", "TER": "TER",
    "RT": "RegioTram", "R": "Regionalzug", "REX": "Regionalexpress", "OS": "Osobní vlak", "RR": "Rychlík",
    "RJX": "Railjet Xpress", "RJ": "Railjet", "NJ": "Nightjet", "EN": "EuroNight", "EC": "EuroCity",
    "ECE": "EuroCity-Express", "ECM": "EuroCity", "IC": "Intercity", "ICE": "ICE",
}

# Flux allemands (gtfs.de) : toutes les compagnies qui roulent en Allemagne dans deux flux. Un train est rattaché
# à sa vraie compagnie (agency_name) : à l'opérateur TrainNomad qui la publie par ailleurs (un EuroCity SBB est un
# train SBB, pas DB), ou à un opérateur créé pour les grandes compagnies étrangères sans flux propre (un Nightjet
# est un train ÖBB). Les autres restent dans leur flux (DB, DB_REGIO), leur marque dans le type affiché.
DE_AGENCY_OPERATOR = {
    "SBB": "SWISS", "THURBO": "SWISS", "Nederlandse Spoorwegen": "NS", "SNCF": "SNCF", "SNCB": "SNCB",
    "EUROSTAR": "EUROSTAR", "European Sleeper": "EUROPEAN_SLEEPER", "Trenitalia": "TRENITALIA",
    "ÖBB": "OBB", "PKP Intercity": "PKP", "Ceske Drahy": "CD", "MAV": "MAV", "Dänische Staatsbahnen": "DSB",
    "CFL": "CFL", "ZSSK": "ZSSK", "HZZP": "HZPP",
}
# Flux tchèque (CZECH/ingest_cz_gtfs.py) : les compagnies qui vendent leurs propres billets ont leur opérateur,
# sans quoi un RegioJet suivi d'un ČD ferait un seul billet ČD sur le site ; les petites compagnies régionales
# (KŽC, AŽD, Zubačka...) restent dans le flux CD, leur marque dans le type affiché
CZ_AGENCY_OPERATOR = {
    "RegioJet a.s.": "REGIOJET", "RegioJet ÚK a.s.": "REGIOJET",
    "Leo Express s.r.o.": "LEO_EXPRESS", "Leo Express Tenders s.r.o.": "LEO_EXPRESS",
    "ARRIVA vlaky s.r.o.": "ARRIVA_CZ", "GW Train Regio a.s.": "GW_TRAIN", "Die Länderbahn CZ s.r.o.": "TRILEX",
    "European Sleeper Coöperatie U.A. - žadatel": "EUROPEAN_SLEEPER",
}
# Flux polonais (POLAND/ingest_pl_gtfs.py) : chaque compagnie vend ses billets, PKP Intercity reste dans le flux PKP
PL_AGENCY_OPERATOR = {
    "PolRegio": "POLREGIO", "Koleje Mazowieckie": "KOLEJE_MAZOWIECKIE", "Koleje Śląskie": "KOLEJE_SLASKIE",
    "Koleje Dolnośląskie": "KOLEJE_DOLNOSLASKIE", "Koleje Wielkopolskie": "KOLEJE_WIELKOPOLSKIE",
    "Koleje Małopolskie": "KOLEJE_MALOPOLSKIE", "Łódzka Kolej Aglomeracyjna": "LKA", "Arriva RP": "ARRIVA_PL",
    "RegioJet": "REGIOJET", "Leo Express": "LEO_EXPRESS",
}
# Flux slovaque (SLOVAKIA/ingest_sk_gtfs.py) : ZSSK reste dans le flux ZSSK
SK_AGENCY_OPERATOR = {
    "RegioJet,a.s.": "REGIOJET", "Leo Express s.r.o.": "LEO_EXPRESS", "Leo Express Slovensko s.r.o.": "LEO_EXPRESS",
}
# Flux hongrois (HUNGARY/ingest_hu_gtfs.py) : MÁV reste dans le flux MAV
HU_AGENCY_OPERATOR = {"GYSEV Zrt.": "GYSEV"}
# Flux roumain (ROMANIA/ingest_ro_xml.py) : CFR Călători reste dans le flux CFR, chaque compagnie privée vend ses billets
RO_AGENCY_OPERATOR = {
    "Regio Călători": "REGIO_CALATORI", "Transferoviar Călători": "TRANSFEROVIAR",
    "InterRegional Călători": "INTERREGIONAL", "Softrans": "SOFTRANS",
    "Astra Trans Carpatic": "ASTRA_TRANS_CARPATIC", "Ferotrafic": "FEROTRAFIC",
}
# Flux danois (DENMARK/ingest_dk_gtfs.py) : les trains suédois qui y passent vendent leurs propres billets
DK_AGENCY_OPERATOR = {"Skånetrafiken": "SKANETRAFIKEN", "Snälltåget AB": "SNALLTAGET"}
# Flux norvégien (NORWAY/ingest_no_gtfs.py) : Vy reste dans le flux VY
NO_AGENCY_OPERATOR = {"SJ Nord": "SJ_NORD", "Go-Ahead Norge AS": "GO_AHEAD_NORGE", "Flytoget": "FLYTOGET"}
# Flux suédois (SWEDEN/ingest_se_gtfs.py) : SJ reste dans le flux SJ ; trains régionaux sous leur autorité organisatrice
SE_AGENCY_OPERATOR = {
    "Snälltåget": "SNALLTAGET", "Öresundståg": "SKANETRAFIKEN", "Skånetrafiken": "SKANETRAFIKEN",
    "Vy Norge": "VY", "Vy Tåg": "VY", "SJ Nord": "SJ_NORD", "VR Snabbtåg": "VR_SNABBTAG",
    "Mälartåg": "MALARTAG", "Västtrafik": "VASTTRAFIK", "Norrtåg": "NORRTAG", "Arlanda Express": "ARLANDA_EXPRESS",
    "Tåg i Bergslagen": "TAG_I_BERGSLAGEN", "Tågåkeriet i Bergslagen": "TAG_I_BERGSLAGEN",
    "Krösatåg": "KROSATAG", "Krösatågen Öst": "KROSATAG", "Krösatågen Syd": "KROSATAG",
    "Jönköpings Länstrafik": "KROSATAG", "Värmlandstrafik": "VARMLANDSTRAFIK",
    "Östgötatrafiken": "OSTGOTATRAFIKEN", "X-trafik": "X_TRAFIK", "Inlandsbanan": "INLANDSBANAN",
}
AGENCY_OPERATOR = {"DB": DE_AGENCY_OPERATOR, "DB_REGIO": DE_AGENCY_OPERATOR, "CD": CZ_AGENCY_OPERATOR,
                   "PKP": PL_AGENCY_OPERATOR, "ZSSK": SK_AGENCY_OPERATOR, "MAV": HU_AGENCY_OPERATOR, "CFR": RO_AGENCY_OPERATOR,
                   "DSB": DK_AGENCY_OPERATOR, "VY": NO_AGENCY_OPERATOR,
                   "SJ": SE_AGENCY_OPERATOR}
# Opérateurs sans GTFS propre, ajoutés au réseau dès qu'un de leurs trains y entre (nom affiché par l'API)
EXTRA_OPERATORS = {
    "OBB": "ÖBB", "PKP": "PKP", "CD": "ČD",
    "MAV": "MÁV", "DSB": "DSB", "CFL": "CFL", "ZSSK": "ZSSK",
    "HZPP": "HŽPP",
    "REGIOJET": "RegioJet", "LEO_EXPRESS": "Leo Express", "ARRIVA_CZ": "Arriva", "GW_TRAIN": "GW Train",
    "TRILEX": "trilex",
    "POLREGIO": "PolRegio", "KOLEJE_MAZOWIECKIE": "Koleje Mazowieckie", "KOLEJE_SLASKIE": "Koleje Śląskie",
    "KOLEJE_DOLNOSLASKIE": "Koleje Dolnośląskie", "KOLEJE_WIELKOPOLSKIE": "Koleje Wielkopolskie",
    "KOLEJE_MALOPOLSKIE": "Koleje Małopolskie", "LKA": "ŁKA", "ARRIVA_PL": "Arriva",
    "GYSEV": "GYSEV",
    "REGIO_CALATORI": "Regio Călători", "TRANSFEROVIAR": "Transferoviar Călători",
    "INTERREGIONAL": "InterRegional Călători", "SOFTRANS": "Softrans",
    "ASTRA_TRANS_CARPATIC": "Astra Trans Carpatic", "FEROTRAFIC": "Ferotrafic",
    "SKANETRAFIKEN": "Skånetrafiken", "SNALLTAGET": "Snälltåget",
    "SJ_NORD": "SJ Nord", "GO_AHEAD_NORGE": "Go-Ahead Norge", "FLYTOGET": "Flytoget",
    "VR_SNABBTAG": "VR Snabbtåg", "MALARTAG": "Mälartåg", "VASTTRAFIK": "Västtrafik", "NORRTAG": "Norrtåg",
    "ARLANDA_EXPRESS": "Arlanda Express", "TAG_I_BERGSLAGEN": "Tåg i Bergslagen", "KROSATAG": "Krösatåg",
    "VARMLANDSTRAFIK": "Värmlandstrafik", "OSTGOTATRAFIKEN": "Östgötatrafiken", "X_TRAFIK": "X-trafik",
    "INLANDSBANAN": "Inlandsbanan",
}
# Marque affichée devant le type des trains régionaux allemands ("HLB Regionalbahn") : le logo en dépend.
# Les autres compagnies gardent leur nom, sans forme juridique ("NordWestBahn", "metronom").
DE_REGIO_BRANDS = [
    (r"^(800151 )?DB Regio|^DB RegioNetz|^Gesamtnetz der deutschen Bahn", "DB"),
    (r"^Hessische Landesbahn", "HLB"), (r"^Ostdeutsche Eisenbahn", "ODEG"), (r"^VIAS", "VIAS"),
    (r"^agilis", "agilis"), (r"Arverio", "Arverio"), (r"^Erfurter Bahn", "Erfurter Bahn"),
    (r"^Süd-Thüringen-Bahn", "Süd-Thüringen-Bahn"), (r"^(\w+(-express)?) - Die Länderbahn", r"\1"),
    (r"^Bayerische Regiobahn", "BRB"), (r"^KVG M$", "RegioTram Kassel"), (r"^AKN", "AKN"),
    (r"^NEB ", "NEB"), (r"^Nordbahn", "nordbahn"), (r"^Südwestdeutsche Verkehrs", "SWEG"),
    (r"^ABELLIO", "Abellio"), (r"^cantus", "cantus"), (r"^EVB ", "EVB"), (r"^MittelrheinBahn", "MittelrheinBahn"),
    (r"^Harzer Schmalspurbahn", "HSB"), (r"^Hanseatische Eisenbahn", "Hanseatische Eisenbahn"),
    (r"^AUTOZUG Sylt", "Autozug Sylt"),
]


def de_regio_brand(agency: str) -> str:
    for pattern, brand in DE_REGIO_BRANDS:
        m = re.search(pattern, agency)
        if m:
            return m.expand(brand)  # "\1" : sous-marque de Die Länderbahn (alex, trilex...)
    return re.sub(r"\s+(GmbH|AG|mbH|Verkehrsgesellschaft|Eisenbahngesellschaft)\b.*$", "", agency).strip()

# GTFS tchèque (CZECH/ingest_cz_gtfs.py) : trip_short_name = catégorie + numéro ("SC 516", "rj 578") ;
# type affiché = marque + produit ("ČD SuperCity", "RegioJet Rychlík", "Arriva Osobní vlak"), comme les flux
# allemand et autrichien. Casse gardée : "rj" = railjet de ČD, "RJ" = train RegioJet.
CD_CATEGORIES = {
    "Os": "Osobní vlak", "Sp": "Spěšný vlak", "R": "Rychlík", "Rx": "Rychlík", "Ex": "Expres", "AEx": "Expres",
    "IC": "InterCity", "EC": "EuroCity", "EN": "EuroNight", "NJ": "Nightjet", "SC": "SuperCity", "rj": "Railjet",
    "RJ": "RegioJet", "LE": "Leo Express", "TL": "Osobní vlak", "TLX": "Expres", "ES": "European Sleeper",
}
# agency_name -> marque ; les autres compagnies gardent leur nom, sans forme juridique ("Zubačka provoz")
CD_BRANDS = {
    "České dráhy, a.s.": "ČD", "RegioJet a.s.": "RegioJet", "RegioJet ÚK a.s.": "RegioJet",
    "Leo Express s.r.o.": "Leo Express", "Leo Express Tenders s.r.o.": "Leo Express", "ARRIVA vlaky s.r.o.": "Arriva",
    "Die Länderbahn CZ s.r.o.": "trilex", "GW Train Regio a.s.": "GW Train", "KŽC Doprava, s.r.o.": "KŽC",
    "AŽD Praha, s.r.o.": "AŽD", "European Sleeper Coöperatie U.A. - žadatel": "European Sleeper",
    "Prvá Slovenská železničná, akciová spoločnosť": "PSŽ",
}


def cd_brand(agency: str) -> str:
    return CD_BRANDS.get(agency) or re.sub(r",?\s+(a\.\s?s\.|s\.\s?r\.\s?o\.|o\.p\.s\.|z\.s\.|SE|spolek)$", "",
                                           agency).strip()

# GTFS polonais (POLAND/ingest_pl_gtfs.py) : trip_short_name = catégorie + numéro ("EIP 5406", "R3 19488"),
# catégorie seule dans route_desc du trajet. Type affiché = marque + produit ("PKP Intercity Express InterCity
# Premium", "PolRegio Osobowy", "Koleje Mazowieckie Przyspieszony"). Les catégories régionales sont souvent des
# lignes ("R3", "SKA2", "K7P") : un P final, un "RE" ou une route « Przyspieszony » = train accéléré.
PL_CATEGORIES = {
    "EIP": "Express InterCity Premium", "EIC": "Express InterCity", "IC": "InterCity", "IC+": "InterCity",
    "ICN": "InterCity", "TLK": "TLK", "EC": "EuroCity", "EN": "EuroNight", "MP": "Międzynarodowy Pospieszny",
    "IR": "interREGIO", "ŁS": "Sprinter", "RJ": "RegioJet", "Ex": "Leo Express",
}
PL_BRANDS = {"Łódzka Kolej Aglomeracyjna": "ŁKA", "Arriva RP": "Arriva"}


def pl_label(cat: str, route: dict) -> str:
    if route.get("route_type") == "3":
        return "Bus"  # bus de remplacement d'un train
    if cat in PL_CATEGORIES:
        return PL_CATEGORIES[cat]
    if re.fullmatch(r"\w+P|RE\d*", cat) or "Przyspieszony" in route.get("route_long_name", ""):
        return "Przyspieszony"
    return "Osobowy"

# GTFS slovaque (SLOVAKIA/ingest_sk_gtfs.py) : trip_short_name = catégorie + numéro ("EC 120", "rj 1033"),
# casse gardée comme en Tchéquie. Type affiché = marque + produit ("ZSSK Rýchlik", "ČD SuperCity").
SK_CATEGORIES = {
    "Os": "Osobný vlak", "Zr": "Zrýchlený vlak", "R": "Rýchlik", "RRR": "Regionálny rýchlik",
    "REX": "Regionálny expres", "Ex": "Expres", "IC": "InterCity", "EC": "EuroCity", "EN": "EuroNight",
    "SC": "SuperCity", "rj": "Railjet", "rjx": "Railjet Xpress", "RJ": "RegioJet", "LE": "Leo Express",
}
# trains ČD (Pendolino, railjet Prague - Vienne) et ÖBB (railjet xpress) publiés sous l'agence ZSSK
SK_CATEGORY_BRANDS = {"SC": "ČD", "rj": "ČD", "rjx": "ÖBB"}
SK_BRANDS = {"Železničná spoločnosť Slovensko, a.s.": "ZSSK", "RegioJet,a.s.": "RegioJet",
             "Leo Express s.r.o.": "Leo Express", "Leo Express Slovensko s.r.o.": "Leo Express"}

# GTFS hongrois (HUNGARY/ingest_hu_gtfs.py) : trip_short_name = catégorie abrégée + numéro ("IC 950", "Gy 822"),
# catégorie seule dans route_desc. Type affiché = marque + produit ("MÁV InterCity", "GYSEV Személyvonat").
HU_CATEGORIES = {
    "IC": "InterCity", "IR": "InterRégió", "Gy": "Gyorsvonat", "S": "Sebesvonat", "Ex": "Expresszvonat",
    "Sz": "Személyvonat", "ER": "EuroRegio", "EC": "EuroCity", "EN": "EuroNight", "RJ": "Railjet",
    "RJX": "Railjet Xpress", "TT": "Tram-train", "S-Bahn": "S-Bahn", "Bus": "Bus",
}
HU_BRANDS = {"MÁV Személyszállítási Zrt.": "MÁV", "GYSEV Zrt.": "GYSEV"}

# GTFS irlandais (IRELAND/ingest_ie_gtfs.py) : trip_short_name = code du train Irish Rail ("A101", "E215"),
# catégorie dans route_desc. L'Enterprise Dublin - Belfast (Irish Rail + Translink) garde son nom seul.
# GTFS croate (CROATIA/ingest_hr_gtfs.py) et slovène (SLOVENIA/ingest_si_gtfs.py) : numéro du train seul,
# sans catégorie (IC, regional...) ; type affiché = marque + "Vlak", ou "Bus" pour un bus de remplacement
# (route_type 3).
BALKAN_BRANDS = {"HZPP": "HŽPP", "SZ": "SŽ"}

IE_TYPES = {"Enterprise": "Enterprise", "InterCity": "Irish Rail InterCity", "Commuter": "Irish Rail Commuter",
            "DART": "Irish Rail DART"}

# Ferries entre les îles Britanniques et le continent (FERRIES/ingest_ferries.py) : type affiché par compagnie.
# Les passagers à pied doivent être enregistrés avant le départ (environ 45 minutes chez Brittany Ferries et
# DFDS) : comme l'enregistrement Eurostar, le moteur ne propose pas d'arriver au port après.
# cars longue distance britanniques (UK_COACH/ingest_uk_coach.py) : opérateur -> type affiché
UK_COACH_TYPES = {"NATIONAL_EXPRESS": "National Express", "SCOTTISH_CITYLINK": "Scottish Citylink", "EMBER": "Ember"}
# cars longue distance irlandais, estoniens, norvégiens, suédois, slovènes (CARS_EUROPE/ingest_cars_europe.py)
EUROPE_COACH_TYPES = {
    "BUS_EIREANN": "Bus Éireann",
    "AIRCOACH": "Aircoach",
    "IRISH_CITYLINK": "Irish Citylink",
    "DUBLIN_COACH": "Dublin Coach",
    "JJ_KAVANAGH": "JJ Kavanagh",
    "WEXFORD_BUS": "Wexford Bus",
    "LUX_EXPRESS": "Lux Express",
    "GOBUS": "GoBus",
    "ESTONIAN_LINES": "Estonian Lines",
    "NOR_WAY": "NOR-WAY",
    "VY_BUSS": "Vy Buss",
    "VY_BUS4YOU": "Vy Bus4You",
    "ARRIVA_SI": "Arriva Slovenija",
    "NOMAGO": "Nomago",
    "APMS": "AP Murska Sobota",
    "Y_BUSS": "Y-Buss",
    "MASEXPRESSEN": "Masexpressen",
    "BERGKVARA": "Bergkvara",
    "VASTERVIK_EXPRESS": "Västervik Express",
    "SILVERLINJEN": "Silverlinjen",
    "KOMBARDO": "Kombardo Expressen",
    "HARJEDALINGEN": "Härjedalingen",
    "COTRAL": "Cotral",
    "ARST_CAR": "ARST Car",
    "CALABRIA_CAR": "Cars Calabre",
    "GALEB": "Galeb",
    "LIVNOBUS": "Livno-Bus",
    "REGIOJET_CAR": "RegioJet Bus",
    "BUSLINE_CZ": "BusLine",
    "ARRIVA_CZ_CAR": "Arriva Bus",
    "UNITED_BUSES": "United Buses",
    "TRADO_BUS": "Trado-Bus",
    "SAD_PRESOV": "SAD Prešov",
    "SAD_HUMENNE": "SAD Humenné",
    "SAD_ZVOLEN": "SAD Zvolen",
    "ARRIVA_MICHALOVCE": "Arriva Michalovce",
    "PLUSBUS": "PlusBus",
}

# cars interurbains des régions françaises (CARS_REGIONS/ingest_cars_regions.py)
REGION_COACH_TYPES = {
    "BREIZHGO_CAR": "BreizhGo Car",
    "ALEOP_CAR": "Aléop Car",
    "NOMAD_CAR": "NOMAD Car",
    "REMI_CAR": "Rémi Car",
    "MOBIGO_CAR": "Mobigo Car",
    "LIO_CAR": "liO Car",
    "FLUO_CAR": "Fluo Car",
    "ZOU_PROXIMITE": "ZOU! Proximité",
    "ARA_CAR": "Cars Région Auvergne-Rhône-Alpes",
    "NAQ_CAR": "Cars Région Nouvelle-Aquitaine",
    "HDF_CAR": "Cars Hauts-de-France",
    "GUINGAMP_PAIMPOL": "Guingamp-Paimpol Mobilité",
    "CORSE_CAR": "Via Strada",
}

FERRY_TYPES = {"BRITTANY_FERRIES": "Brittany Ferries", "TRANSMANCHE": "DFDS", "IRISH_FERRIES": "Irish Ferries"}
FERRY_CHECKIN_MIN = 45
# Ferries d'Europe (FERRIES_EUROPE/ingest_ferries_europe.py) : opérateur -> (type affiché, minutes à quai avant le
# départ). Valeurs prudentes choisies par TrainNomad, aucun flux ne les publie : 45 pour les grands navires, 5 à 15
# pour les traversées courtes où l'on monte à pied.
EUROPE_FERRIES = {
    "CORSICA_LINEA": ("Corsica Linea", 45),
    "CORSICA_FERRIES": ("Corsica Ferries", 45),
    "YEU_CONTINENT": ("Yeu-Continent", 15),
    "ILES_BRETAGNE": ("Bateau îles bretonnes", 15),
    "GIRONDE_FERRIES": ("Bac de la Gironde", 10),
    "TS_LAEVAD": ("TS Laevad", 10),
    "FJORD_LINE": ("Fjord Line", 45),
    "NORDLAND": ("Nordland (bateau)", 10),
    "MOLSLINJEN": ("Molslinjen", 15),
    "SAMSO_REDERI": ("Samsø Rederi", 10),
    "AEROFAERGERNE": ("Ærøfærgerne", 10),
    "LAESOEFAERGEN": ("Læsøfærgen", 10),
    "CALMAC": ("Caledonian MacBrayne", 10),
    "NORTHLINK": ("NorthLink Ferries", 45),
    "PENTLAND_FERRIES": ("Pentland Ferries", 30),
    "DOEKSEN": ("Rederij Doeksen", 10),
    "TESO": ("TESO", 5),
    "WAGENBORG": ("Wagenborg", 10),
    "WESTERSCHELDE_FERRY": ("Westerschelde Ferry", 5),
}
# saisonniers, comme Brittany Ferries : jamais prolongés au-delà de l'horaire publié
PROLONGER_EXCLUS |= set(EUROPE_FERRIES)

# type d'arrêt (colonne « type » du référentiel) -> section stop.kind de network.bin ; le serveur l'expose
# (« kind »: "port", "bus") pour que le front affiche un bateau ou un bus au lieu d'un train. 0 = gare, et tout
# arrêt hors référentiel. Section facultative pour le serveur : un network.bin plus ancien se charge sans.
STOP_KINDS = {"port": 1, "arret_car": 2}

# route_short_name du GTFS SNCB/NMBS (Belgique) -> type affiché
# (catégories normalisées par SNCB/ingest_sncb_gtfs.py ; S1..S64 sont regroupés sous "S")
SNCB_TYPES = {
    "IC": "SNCB InterCity",
    "L": "SNCB Local",
    "P": "SNCB Heure de pointe",
    "S": "SNCB S-Train",
    "T": "SNCB Touristique",
    "EXT": "SNCB Extra",
    "EC": "SNCB EuroCity",
    "ICE": "SNCB ICE",
    "NJ": "SNCB Nightjet",
    "TRN": "SNCB Train",
}


# ---------------------------------------------------------------------------
# Utilitaires
# ---------------------------------------------------------------------------

def normalize_name(s: str) -> str:
    s = unicodedata.normalize("NFD", s or "")
    s = "".join(c for c in s if unicodedata.category(c) != "Mn").lower()
    return " ".join(re.sub(r"[^a-z0-9]", " ", s).split())


def haversine_km(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def to_float(v):
    try:
        f = float(v)
        return None if math.isnan(f) else f
    except (TypeError, ValueError):
        return None


def raw_coords(raw):
    """Position d'un arrêt du flux, ou (None, None) : certains flux publient leurs gares étrangères à 0,0
    (NS : Oberhausen-Holten, Salzburg Hbf ; ČD : Bad Schandau, Zittau), ce n'est pas une position."""
    lat, lon = to_float(raw.get("stop_lat")), to_float(raw.get("stop_lon"))
    if lat is None or lon is None or (abs(lat) < 0.01 and abs(lon) < 0.01):
        return None, None
    return lat, lon


# mots ignorés pour reconnaître une gare à son seul nom (« Salzburg Hbf » = « Salzburg Hauptbahnhof »,
# « Unterretzbach z » = « Unterretzbach zastávka », « Gmünd NÖ » = « Gmünd Bahnhof »)
NAME_NOISE = {"hbf", "hauptbahnhof", "bf", "bhf", "bahnhof", "hp", "z", "zastavka", "b", "bei", "no", "sachs", "s"}


def name_keys(name: str) -> set:
    """Formes d'un nom de gare comparées entre flux : nom entier, sans parenthèses, avant la barre oblique
    (« Hohenau/March Bahnhof »), chacune avec et sans les mots de NAME_NOISE."""
    name = (name or "").replace("ß", "ss")
    forms = {normalize_name(name), normalize_name(re.sub(r"\(.*?\)", " ", name)), normalize_name(name.split("/")[0])}
    forms |= {" ".join(w for w in f.split() if w not in NAME_NOISE) for f in forms}
    return {f for f in forms if f}


def read_gtfs(z: zipfile.ZipFile, name: str):
    if name not in z.namelist():
        return None
    df = pd.read_csv(z.open(name), dtype=str, keep_default_na=False, encoding="utf-8-sig")
    df.columns = [c.strip().replace("﻿", "").lower() for c in df.columns]
    for c in df.columns:
        df[c] = df[c].str.strip()
    return df


def parse_minutes(series: pd.Series) -> np.ndarray:
    """'8:30:00' / '25:10:00' -> minutes depuis le début du jour de service."""
    # Remplacer les strings vides par "0:00:00" pour éviter les erreurs de parsing
    series = series.fillna("0:00:00").replace("", "0:00:00")
    parts = series.str.split(":", n=2, expand=True)
    return (parts[0].astype(int) * 60 + parts[1].astype(int)).to_numpy(np.int32)


def number_key(number: str) -> str:
    """Numéro de train comparable d'un flux à l'autre : ses chiffres ("EC 163" -> "163"), sinon tel quel."""
    digits = re.sub(r"\D", "", number)
    return digits or number


def merge_days(t: dict, days: int, est: int):
    """Ajoute à un trajet des jours de circulation, dont `est` estimés : un jour réel d'un côté reste réel."""
    real = (t["days"] & ~t.get("est", 0)) | (days & ~est)
    t["days"] |= days
    t["est"] = t["days"] & ~real


def covers(stops, arr, dep, sub_stops, sub_arr, sub_dep, tol=0, missing=0) -> bool:
    """Le trajet (stops, arr, dep) dessert les arrêts de sub_* aux mêmes horaires (à tol minutes près).
    missing : nombre d'arrêts intermédiaires de sub_* que l'autre flux peut ne pas publier
    (ex. Darmstadt, desserte intérieure allemande absente du GTFS SNCF)."""
    pos = {s: i for i, s in enumerate(stops)}
    if sub_stops[0] not in pos or sub_stops[-1] not in pos:
        return False
    absent = sum(1 for s in sub_stops[1:-1] if s not in pos)
    if absent > missing or len(sub_stops) - absent < 3 and absent:
        return False
    return (all(abs(dep[pos[s]] - sub_dep[i]) <= tol for i, s in enumerate(sub_stops[:-1]) if s in pos)
            and abs(arr[pos[sub_stops[-1]]] - sub_arr[-1]) <= tol)


# ---------------------------------------------------------------------------
# Téléchargement
# ---------------------------------------------------------------------------

def fetch_feed(op: dict, refresh: bool) -> str | None:
    if op.get("gtfs_path"):
        # GTFS produit dans le dépôt par un autre workflow (ex. UK/ingest_uk_gtfs.py)
        path = os.path.join(BASE_DIR, op["gtfs_path"])
        if not os.path.exists(path):
            logging.warning(f"  [{op['id']}] {path} introuvable, opérateur ignoré")
            return None
        logging.info(f"  [{op['id']}] GTFS local {op['gtfs_path']} ({os.path.getsize(path) / 1e6:.1f} Mo)")
        return path

    os.makedirs(FEEDS_DIR, exist_ok=True)
    path = os.path.join(FEEDS_DIR, f"{op['id']}.zip")
    if not refresh and os.path.exists(path) and time.time() - os.path.getmtime(path) < FEED_MAX_AGE_H * 3600:
        logging.info(f"  [{op['id']}] GTFS en cache ({os.path.getsize(path) / 1e6:.1f} Mo)")
        return path

    logging.info(f"  [{op['id']}] Téléchargement {op['gtfs_url']}")
    tmp = path + ".part"
    headers = {}
    api_key = op.get("api_key") or os.environ.get(f"{op['id']}_API_KEY")
    if api_key:
        if op.get("nap_api_key_header"):
            # Format NAP (Punto de Acceso Nacional) : use ApiKey header
            headers = {
                "ApiKey": api_key,
                "accept": "application/octet-stream",
            }
        else:
            # Format standard : use Bearer token
            headers = {
                "Authorization": f"Bearer {api_key}",
                "X-API-KEY": api_key,
            }
    try:
        with requests.get(op["gtfs_url"], headers=headers, stream=True, timeout=300) as r:
            r.raise_for_status()
            with open(tmp, "wb") as f:
                shutil.copyfileobj(r.raw, f)
    except requests.exceptions.SSLError:
        # Certains serveurs (Eurostar) n'envoient pas leur certificat intermédiaire :
        # curl sait le récupérer, requests non.
        logging.warning(f"  [{op['id']}] Erreur SSL avec requests, nouvel essai avec curl")
        curl_cmd = ["curl", "-sSfL", "-o", tmp, op["gtfs_url"]]
        if op.get("api_key"):
            if op.get("nap_api_key_header"):
                # Format NAP
                curl_cmd.extend(["-H", f"ApiKey: {op['api_key']}", "-H", "accept: application/octet-stream"])
            else:
                # Format standard
                curl_cmd.extend(["-H", f"Authorization: Bearer {op['api_key']}", "-H", f"X-API-KEY: {op['api_key']}"])
        try:
            subprocess.run(curl_cmd, check=True)
        except subprocess.CalledProcessError as e:
            logging.warning(f"  [{op['id']}] Échec du téléchargement curl : {e}, opérateur ignoré")
            return None
    except requests.exceptions.HTTPError as e:
        logging.warning(f"  [{op['id']}] Échec HTTP {e.response.status_code} : {e}, opérateur ignoré")
        return None
    except requests.exceptions.RequestException as e:
        logging.warning(f"  [{op['id']}] Échec du téléchargement : {e}, opérateur ignoré")
        return None
    try:
        zipfile.ZipFile(tmp).testzip()
    except zipfile.BadZipFile:
        logging.warning(f"  [{op['id']}] Fichier ZIP invalide, opérateur ignoré")
        return None
    os.replace(tmp, path)
    return path


# ---------------------------------------------------------------------------
# Référentiel des gares (stations.csv, format Trainline)
# ---------------------------------------------------------------------------

class StationRef:
    def __init__(self, path: str):
        logging.info("📖 Chargement de stations.csv")
        cols = ["id", "name", "uic", "uic8_sncf", "latitude", "longitude", "parent_station_id",
                "country", "time_zone", "is_city", "renfe_id", "atoc_id", "trenitalia_id", "cp_id", "cff_id", "same_as",
                "db_id"]
        # Charger uniquement les colonnes existantes
        all_cols = pd.read_csv(path, sep=";", nrows=0, encoding="utf-8").columns.tolist()
        cols = [c for c in cols if c in all_cols]
        df = pd.read_csv(path, sep=";", dtype=str, keep_default_na=False, usecols=cols, encoding="utf-8")
        extra_path = os.path.join(os.path.dirname(path), "stations_extra.csv")
        if os.path.exists(extra_path):
            extra = pd.read_csv(extra_path, sep=";", dtype=str, keep_default_na=False, encoding="utf-8")
            extra = extra[~extra["id"].isin(set(df["id"]))]
            df = pd.concat([df, extra.reindex(columns=cols, fill_value="")], ignore_index=True)
            logging.info(f"   + {len(extra)} gares de stations_extra.csv (OpenStreetMap)")
        self.rows = {}
        self.by_uic, self.by_uic8, self.by_renfe, self.by_atoc, self.by_trenitalia, self.by_cp, self.by_cff = {}, {}, {}, {}, {}, {}, {}
        self.by_db = {}  # numéro EVA DB (colonne db_id)
        for r in df.itertuples(index=False):
            self.rows[r.id] = {
                "id": r.id, "name": r.name, "lat": to_float(r.latitude), "lon": to_float(r.longitude),
                "parent": r.parent_station_id.removesuffix(".0"), "country": r.country[:2].upper(),
                "tz": r.time_zone, "is_city": r.is_city == "t", "same_as": r.same_as.removesuffix(".0"),
                "uic": r.uic,
            }
            if r.uic:
                self.by_uic[r.uic] = r.id
            if r.uic8_sncf:
                self.by_uic8[r.uic8_sncf] = r.id
            if r.renfe_id:
                self.by_renfe[r.renfe_id] = r.id
            if r.atoc_id and r.atoc_id not in self.by_atoc:
                self.by_atoc[r.atoc_id] = r.id
            if r.trenitalia_id and r.trenitalia_id not in self.by_trenitalia:
                self.by_trenitalia[r.trenitalia_id] = r.id
            if hasattr(r, "cp_id") and r.cp_id and r.cp_id not in self.by_cp:
                self.by_cp[r.cp_id] = r.id
            if hasattr(r, "cff_id") and r.cff_id and r.cff_id not in self.by_cff:
                self.by_cff[r.cff_id] = r.id
            if getattr(r, "db_id", "") and r.db_id not in self.by_db:
                self.by_db[r.db_id] = r.id
        logging.info(f"   {len(self.rows)} lignes, {len(self.by_uic)} UIC, {len(self.by_cff)} CFF")

    def canonical(self, rid: str) -> str:
        """Suit same_as puis remonte les parents non-ville : un même complexe = une gare."""
        for _ in range(6):
            row = self.rows[rid]
            if row["same_as"] and row["same_as"] in self.rows and row["same_as"] != rid:
                rid = row["same_as"]
                continue
            p = row["parent"]
            if p and p in self.rows and not self.rows[p]["is_city"] and p != rid:
                rid = p
                continue
            break
        return rid

    def city_of(self, rid: str) -> str:
        """Ancêtre le plus haut ; si ce n'est pas une ville, la gare est sa propre ville."""
        seen = set()
        while rid not in seen:
            seen.add(rid)
            p = self.rows[rid]["parent"]
            if not p or p not in self.rows:
                break
            rid = p
        return rid

    def match(self, op_id: str, stop_id: str, stop_code: str):
        op = op_id.upper()
        rid = None
        if op == "SNCF":
            digits = re.sub(r"\D", "", stop_id.rsplit("-", 1)[-1]) or re.sub(r"\D", "", stop_id)
            if len(digits) >= 8:
                rid = self.by_uic8.get(digits[-8:]) or self.by_uic.get(digits[-8:-1])
            elif len(digits) == 7:
                rid = self.by_uic.get(digits)
        elif op == "RENFE":
            rid = self.by_renfe.get(stop_id) or self.by_uic.get("71" + stop_id.zfill(5))
        elif op == "NATIONAL_RAIL":
            # arrêts = codes CRS britanniques, colonne atoc_id de stations.csv
            rid = self.by_atoc.get(stop_id) or self.by_atoc.get(stop_code)
        elif op == "TRENITALIA":
            # stop_code = UIC à 7 chiffres (830000070 -> 8300070), colonne trenitalia_id de stations.csv
            rid = self.by_trenitalia.get(stop_code) or self.by_uic.get(stop_code)
        elif op == "ITALO":
            # Même logique que Trenitalia : UIC italiens
            rid = self.by_trenitalia.get(stop_code) or self.by_uic.get(stop_code)
            if not rid and stop_id:
                # Fallback : chercher UIC dans stop_id
                m = re.search(r"\d{7}", stop_id)
                if m:
                    rid = self.by_uic.get(m.group(0))
        elif op == "CP":
            # CP Portugal : d'abord cp_id, puis UIC (94xxxxx pour Portugal, 71xxxxx pour Espagne via Elvas-Badajoz)
            rid = self.by_cp.get(stop_id)
            if not rid:
                for cand in (stop_code, stop_id):
                    if cand:
                        # Format CP : 94_31039 → 9431039, 71_37606 → 7137606
                        clean = cand.replace("_", "").replace("-", "")
                        # D'abord Portugal (94), puis Espagne (71) pour la liaison transfrontalière
                        m = re.search(r"(94|71)\d{5}", clean)
                        if m:
                            rid = self.by_uic.get(m.group(0))
                            if rid:
                                break
        elif op in ("OUIGO_ES", "IRYO"):
            # Ouigo Espagne, Iryo : mêmes gares que Renfe
            rid = self.by_renfe.get(stop_id) or self.by_uic.get("71" + stop_id.zfill(5))
        elif op == "SWISS":
            # Suisse : stop_id = UIC codes (85xxxxx)
            # Extraire UIC et chercher dans stations.csv
            clean_id = stop_id.split(":")[0] if stop_id and ":" in stop_id else stop_id
            if clean_id and clean_id.startswith("85"):
                rid = self.by_uic.get(clean_id)
            if not rid:
                # Fallback 1 : rechercher UIC dans stop_id
                m = re.search(r"85\d{5}", stop_id or "")
                if m:
                    rid = self.by_uic.get(m.group(0))
            if not rid:
                # Fallback 2 : rechercher via cff_id (colonne stations.csv)
                rid = self.by_cff.get(clean_id or stop_id)
        elif op == "CD":
            # Tchéquie : gare "-SR70ST-CZ-33615", voie "-SR70S-CZ-33615-6" ; UIC = "54" + code SR70,
            # en Tchéquie seulement (les codes des gares étrangères du flux ne sont pas des UIC)
            m = re.match(r"-SR70ST?-CZ-(\d{5})", stop_id or "")
            if m:
                rid = self.by_uic.get("54" + m.group(1))
        elif op == "MAV":
            # Hongrie : gare "1:005513912", voie "1:005513912_4" ; UIC = chiffres après "00" (5513912). Les arrêts
            # de bus de remplacement ("1:v.0055...") ne sont pas des gares
            m = re.match(r"1:00(\d{7})(?:_|$)", stop_id or "")
            if m:
                rid = self.by_uic.get(m.group(1))
        elif op == "DSB":
            # Danemark : stop_id = UIC à 7 chiffres précédé de zéros ("000008600626" = København H), gares
            # étrangères comprises (Malmö C 7400003, Hamburg Hbf 8002549)
            m = re.fullmatch(r"0*(\d{7})", stop_id or "")
            if m:
                rid = self.by_uic.get(m.group(1))
        elif op in ("LTG_LINK", "VIVI", "ELRON", "CFL", "VR"):
            # Luxembourg : stop_id national à 12 chiffres ("000200405060"), pas un UIC ; Finlande : code court de la
            # gare ("HKI" = Helsinki). Pays baltes : aucun UIC dans les flux (Lettonie : "atd-1018395", qui n'est pas un UIC) ; gares
            # rapprochées seulement par codes.csv (referentiel/build_gares_ltg_link.py, _vivi.py, _elron.py)
            rid = None
        elif op in ("SRBIJAVOZ", "BDZ", "MZT", "CFR"):
            # Roumanie : UIC à 7 chiffres (5310017 = București Nord), "RO-936" pour une gare étrangère
            # Serbie et Bulgarie : stop_id = UIC à 7 chiffres (7216001 = Beograd Centar, 52xxxxx en Bulgarie, 53xxxxx
            # pour Bucarest) ; Macédoine du Nord : UIC dans stop_code quand il existe (6500001 = Skopje). Sinon
            # codes.csv (referentiel/build_gares_srbijavoz.py, _bdz.py, _mzt.py)
            code = stop_code if op == "MZT" else stop_id
            rid = self.by_uic.get(code) if re.fullmatch(r"\d{7}", code or "") else None
        elif op in ("VY", "SJ"):
            # Norvège (stop_id NSR:StopPlace) et Suède (stop_id national) : aucun UIC ; gares rapprochées seulement
            # par codes.csv (referentiel/build_gares_vy.py, _sj.py)
            rid = None
        elif op in ("FLIXBUS", "PACO", "ALSA", "ZOU_EXPRESS", "CARS_REGION_EXPRESS", "NATIONAL_EXPRESS", "SCOTTISH_CITYLINK", "EMBER") or op in EUROPE_COACH_TYPES or op in REGION_COACH_TYPES:
            # arrêts de bus (stop_id = UUID Flix, identifiant hexadécimal PACO, 16 chiffres ALSA : jamais un UIC) :
            # rapprochés seulement par codes.csv (referentiel/build_gares_flixbus.py, _paco.py, _alsa.py), jamais à la gare voisine
            rid = None
        elif op in EUROPE_FERRIES:
            # ports (identifiants propres à chaque flux, jamais un UIC) : codes.csv seulement
            # (referentiel/build_gares_ferries_europe.py)
            rid = None
        elif op in ("ZPCG", "HELLENIC_TRAIN"):
            # Monténégro (stop_id internes) et Grèce (stop_id « GR_LARISSA », GREECE/gares.csv) : aucun UIC ;
            # gares rapprochées seulement par codes.csv (referentiel/build_gares_zpcg.py, _hellenic_train.py)
            rid = None
        elif op in ("HZPP", "SZ"):
            # Croatie (stop_id interne "i-o523") et Slovénie (stop_id national à 7 chiffres, "1122804" =
            # Ljubljana, qui n'est PAS un UIC) : gares rapprochées seulement par codes.csv
            # (referentiel/build_gares_hzpp.py, build_gares_sz.py), jamais par un faux UIC
            rid = None
        elif op in ("DB", "DB_REGIO", "FLIXTRAIN", "OBB"):
            # Allemagne / FlixTrain / Autriche : pas d'UIC dans les flux ; GERMANY/ingest_de_gtfs.py,
            # FLIXTRAIN/ingest_flixtrain_gtfs.py et AUSTRIA/ingest_at_gtfs.py ont rapproché chaque gare de
            # stations.csv et écrit son id Trainline dans stop_code
            rid = stop_code if stop_code in self.rows else None
        elif op == "SNCB":
            # Belgique : UIC à 7 chiffres dans le stop_id (88xxxxx en Belgique, 80/84/87/82... à l'étranger)
            #   gare "gs:nmbssncb:S8814001", quai "gs:nmbssncb:8814001_12"
            m = re.search(r"nmbssncb:S?(\d{7})(?:_|$)", stop_id or "")
            if m:
                rid = self.by_uic.get(m.group(1))
        else:
            for cand in (stop_code, stop_id):
                m = re.search(r"\d{7,8}", cand or "")
                if m:
                    d = m.group(0)
                    rid = self.by_uic.get(d[:7]) or self.by_uic8.get(d)
                    if rid:
                        break
        return self.canonical(rid) if rid else None


# ---------------------------------------------------------------------------
# Base des gares TrainNomad (referentiel/gares.csv, villes.csv, codes.csv, écrits par referentiel/fusion.py)
# ---------------------------------------------------------------------------

class Referentiel:
    """Une gare = une ligne de gares.csv, rattachée à une ville de villes.csv ; codes.csv donne tous
    les identifiants d'une gare, dont les stop_id de chaque opérateur (source = id de l'opérateur).
    Un opérateur absent de la base passe encore par stations.csv (StationRef)."""

    def __init__(self, folder: str):
        self.gares, self.villes = {}, {}
        self.by_code = {}       # (opérateur, stop_id) -> id de gare
        self.by_uic = {}        # UIC 7 chiffres -> id de gare
        self.by_name = defaultdict(set)  # forme du nom (name_keys) -> ids de gare
        self.city_by_name = defaultdict(list)  # (nom normalisé, pays) -> villes
        paths = [os.path.join(folder, f) for f in ("gares.csv", "villes.csv", "codes.csv")]
        if not all(os.path.exists(p) for p in paths):
            logging.warning(f"⚠️ {folder} incomplet : gares rapprochées avec stations.csv uniquement")
            return
        logging.info("📖 Chargement du référentiel (gares.csv, villes.csv, codes.csv)")
        gares, villes, codes = (pd.read_csv(p, sep=";", dtype=str, keep_default_na=False, encoding="utf-8")
                                for p in paths)
        for v in villes.to_dict("records"):
            self.villes[v["id"]] = {"id": v["id"], "name": v["nom_fr"], "country": v["pays"],
                                    "lat": to_float(v["lat"]), "lon": to_float(v["lon"]),
                                    "parent": v.get("ville_parent", "")}
        for v in self.villes.values():
            self.city_by_name[(normalize_name(v["name"]), v["country"])].append(v)
        for g in gares.to_dict("records"):
            self.gares[g["id"]] = {
                "id": g["id"], "name": g.get("nom_force") or g["nom_fr"], "uic": g["uic"],
                "lat": to_float(g["lat"]), "lon": to_float(g["lon"]), "country": g["pays"], "tz": g["fuseau"],
                "city": self.top_city(g["ville_id"], g["pays"]),
                "kind": STOP_KINDS.get(g["type"], 0),
            }
            if g["uic"]:
                self.by_uic[g["uic"]] = g["id"]
            for n in {g["nom_fr"], g.get("nom_local", ""), g.get("nom_en", ""), g.get("nom_force", "")}:
                for k in name_keys(n):
                    self.by_name[k].add(g["id"])
        for gid, source, code in zip(codes["gare_id"], codes["source"], codes["code"]):
            if gid in self.gares:
                self.by_code[(source.upper(), code)] = gid
        logging.info(f"   {len(self.gares)} gares, {len(self.villes)} villes, {len(self.by_code)} codes")

    def top_city(self, vid: str, country: str) -> str:
        """Suit ville_parent (id de ville, ou nom d'une ville du même pays) : Saint-Gilles -> Bruxelles."""
        for _ in range(5):
            parent = self.villes.get(vid, {}).get("parent", "")
            if parent and parent not in self.villes:
                named = self.city_by_name.get((normalize_name(parent), country), [])
                parent = named[0]["id"] if named else ""
            if not parent or parent == vid:
                break
            vid = parent
        return vid

    # opérateurs dont les stop_id sont un code standard, rangé sous ce nom dans codes.csv
    # (Royaume-Uni : stop_id = code CRS, referentiel/build_gares_uk.py)
    CODE_SOURCES = {"NATIONAL_RAIL": "CRS"}

    def match(self, op_id: str, stop_id: str):
        op = op_id.upper()
        gid = self.by_code.get((op, stop_id)) or self.by_code.get((self.CODE_SOURCES.get(op), stop_id))
        if not gid and op == "PKP" and "_" in stop_id:
            # Pologne : voie absente de codes.csv (« 80416_RAIL_4_4 », les voies utilisées changent à chaque horaire) :
            # sa gare mère « 80416 ». Sans cela, build_traces.py ignorait l'arrêt (Cracovie - Varsovie en trait droit)
            gid = self.by_code.get((op, stop_id.partition("_")[0]))
        return gid

    # mots trop courants pour dire que deux noms désignent la même gare
    GENERIC_WORDS = {"bahnhof", "bf", "hbf", "hauptbahnhof", "gare", "station", "stazione", "estacion", "centraal",
                     "centrale", "central", "hl", "n", "st", "de", "la", "le", "am", "an", "der", "di", "del", "sur"}

    def near(self, lat, lon, name: str, max_km: float = 0.5):
        """Gare de la base à moins de max_km de cette position, avec un mot de son nom en commun (hors mots
        courants) : « Basel Badischer Bahnhof » de stations.csv (sans UIC) = « Basel Bad Bf » de la base."""
        if lat is None or lon is None:
            return None
        if not hasattr(self, "_grid"):
            self._grid = defaultdict(list)
            for g in self.gares.values():
                if g["lat"] is not None and g["lon"] is not None:
                    self._grid[(int(g["lat"] * 50), int(g["lon"] * 50))].append(g)
        words = set(normalize_name(name).split()) - self.GENERIC_WORDS
        if not words:
            return None
        ci, cj = int(lat * 50), int(lon * 50)
        best, best_km = None, max_km
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for g in self._grid.get((ci + di, cj + dj), ()):
                    km = haversine_km(lat, lon, g["lat"], g["lon"])
                    if km <= best_km and words & set(normalize_name(g["name"]).split()):
                        best, best_km = g["id"], km
        return best

    def named(self, name: str, hint=None, max_km: float = 80.0):
        """Gare de la base reconnue à son seul nom, pour un arrêt publié sans position. hint : position d'un
        arrêt voisin dans le même trajet ; il départage les homonymes (Melle en Allemagne ou en Belgique) et
        écarte une gare homonyme lointaine. Sans voisin connu, seulement un nom sans homonyme éloigné."""
        ids = set()
        for k in name_keys(name):
            ids |= self.by_name.get(k, set())
        if not ids:
            # abréviations du flux : « Szkl. Poręba Huta » = « Szklarska Poręba Huta »
            words = (name or "").replace("ß", "ss").split()
            if any(w.endswith(".") for w in words):
                q = [(normalize_name(w), w.endswith(".")) for w in words]
                q = [(t, a) for t, a in q if t]
                for k, gids in self.by_name.items():
                    kt = k.split()
                    if len(kt) == len(q) and all(x == t or (a and x.startswith(t)) for x, (t, a) in zip(kt, q)):
                        ids |= gids
        cands = [self.gares[i] for i in sorted(ids) if self.gares[i]["lat"] is not None]
        if not cands:
            return None
        if hint:
            best = min(cands, key=lambda g: haversine_km(hint[0], hint[1], g["lat"], g["lon"]))
            return best["id"] if haversine_km(hint[0], hint[1], best["lat"], best["lon"]) <= max_km else None
        first = cands[0]
        if all(haversine_km(first["lat"], first["lon"], g["lat"], g["lon"]) <= 20 for g in cands):
            return first["id"]
        return None

    def city_named(self, name: str, country: str, lat, lon, max_km: float = 30.0):
        """Ville de la base portant ce nom, dans ce pays et à proximité (gare venue de stations.csv)."""
        for v in self.city_by_name.get((normalize_name(name), country), []):
            if lat is None or v["lat"] is None or haversine_km(lat, lon, v["lat"], v["lon"]) <= max_km:
                return v
        return None

    def city_near(self, country: str, lat, lon, max_km: float = 3.0):
        """Ville de la base dont le centre est à moins de max_km de ce centre de ville, dans le même pays :
        même ville sous un autre nom (« Wien » de stations.csv = « Vienne » de la base). Le pays évite de
        confondre deux villes homonymes (Vienne en Autriche, Vienne en Isère)."""
        if lat is None or lon is None or not country:
            return None
        if not hasattr(self, "_by_country"):
            self._by_country = defaultdict(list)
            for v in self.villes.values():
                if v["lat"] is not None:
                    self._by_country[v["country"]].append(v)
        best = min(self._by_country.get(country, []), default=None,
                   key=lambda v: haversine_km(lat, lon, v["lat"], v["lon"]))
        return best if best and haversine_km(lat, lon, best["lat"], best["lon"]) <= max_km else None


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------

class NetworkBuilder:
    def __init__(self, operators, ref: StationRef, gares: Referentiel):
        self.operators = operators
        # opérateurs sans GTFS propre (EXTRA_OPERATORS), placés après ceux de operators.json : à part, car la
        # boucle principale parcourt `operators` pour charger les flux
        self.extra_operators = []
        self.city_renames = set()  # villes de stations.csv rattachées par leur position (journal)
        self.ref = ref
        self.gares = gares
        today = datetime.now(timezone.utc).date()
        self.base_date = today - timedelta(days=DAYS_BEFORE)
        self.day_dates = [self.base_date + timedelta(days=i) for i in range(NDAYS)]
        self.day_index = {d.strftime("%Y%m%d"): i for i, d in enumerate(self.day_dates)}

        self.stops = []          # canonical stops (dict)
        self.stop_key_index = {} # key -> index
        self.timezones = []
        self.types = []
        self.trips = {}          # dédoublonnage : clé -> trip dict (bitset OR)
        self.stats = defaultdict(int)
        self.dropped_stops = set()  # arrêts sans position ni gare reconnue, retirés des trajets (journal)

    # -- gares -------------------------------------------------------------

    def intern(self, lst, value):
        try:
            return lst.index(value)
        except ValueError:
            lst.append(value)
            return len(lst) - 1

    # stop_id renumérotés à chaque publication du flux (numéros internes de gtfs.de) : ceux de codes.csv
    # datent du flux lu par referentiel/build_gares_db*.py et désignent ensuite une autre gare (Düren
    # devenait Berlin-Spandau). Ces arrêts passent par leur stop_code (id de stations.csv), puis l'UIC.
    UNSTABLE_STOP_IDS = {"DB", "DB_REGIO"}
    # au-delà, et sans un mot en commun dans le nom, la gare trouvée n'est pas l'arrêt du flux
    MAX_MATCH_KM = 10.0

    def referentiel_gare(self, op_id, raw):
        """Gare de la base pour cet arrêt par son code d'opérateur (codes.csv), ou None."""
        if op_id.upper() in self.UNSTABLE_STOP_IDS:
            return None
        gid = self.gares.match(op_id, raw["stop_id"])
        if gid and self.wrong_gare(raw, self.gares.gares[gid]):
            # code périmé ou réutilisé par l'opérateur (Trenord : Pioltello Limito -> Montello-Gorlago)
            self.stats["stops_code_rejected"] += 1
            return None
        return gid

    def wrong_gare(self, raw, gare) -> bool:
        """Gare trouvée loin de l'arrêt du flux et sans un mot de son nom. Le nom en commun garde les arrêts
        aux coordonnées fausses dans le flux (München Ost chez NS, à 5 000 km de Munich)."""
        lat, lon = raw_coords(raw)
        if None in (lat, lon, gare["lat"], gare["lon"]):
            return False
        if haversine_km(lat, lon, gare["lat"], gare["lon"]) <= self.MAX_MATCH_KM:
            return False
        return not set(normalize_name(raw.get("stop_name", "")).split()) & set(normalize_name(gare["name"]).split())

    def stop_for(self, op_id, raw, agency_tz):
        """Retourne l'index canonique d'un arrêt GTFS (création au besoin)."""
        # 1. code de l'opérateur dans la base des gares ; 2. stations.csv, puis la base par l'UIC ;
        # 3. stations.csv seul (opérateur pas encore dans la base)
        gid = self.referentiel_gare(op_id, raw)
        rid = None if gid else self.ref.match(op_id, raw["stop_id"], raw.get("stop_code", ""))
        if rid and self.wrong_gare(raw, self.ref.rows[rid]):
            # gare de stations.csv mal rapprochée par le script d'ingestion du flux
            self.stats["stops_ref_rejected"] += 1
            rid = None
        if rid:
            gid = self.gares.by_uic.get(self.ref.rows[rid]["uic"])
            if gid and self.wrong_gare(raw, self.gares.gares[gid]):
                # même UIC qu'une autre gare de la base (Klaus in Vorarlberg -> Frankenmarkt) : stations.csv seul
                self.stats["stops_uic_rejected"] += 1
                gid = None
            if not gid:
                # gare de stations.csv sans UIC (ou UIC inconnu de la base) : la gare de la base au même endroit et
                # de même nom, sinon deux gares au même endroit (Basel Bad Bf des flux suisse et allemand) et
                # les trains qui y passent d'un flux à l'autre ne se recollent pas
                row = self.ref.rows[rid]
                gid = self.gares.near(row["lat"], row["lon"], row["name"]) or \
                    self.gares.near(*raw_coords(raw), raw.get("stop_name", ""))
                if gid:
                    self.stats["stops_matched_near"] += 1
        if not gid and not rid and raw_coords(raw)[0] is None:
            # arrêt publié sans position (gare étrangère à 0,0) : la gare de la base qui porte ce nom
            gid = self.gares.named(raw.get("stop_name", ""), raw.get("_hint"))
            if gid:
                self.stats["stops_matched_by_name"] += 1
            else:
                # ni code, ni position, ni nom connu : l'arrêt est retiré des trajets (pas de gare à 0,0)
                self.stats["stops_without_position_dropped"] += 1
                self.dropped_stops.add(f"{op_id}:{raw.get('stop_name') or raw['stop_id']}")
                return None
        if gid:
            key = "tn:" + gid
            self.stats["stops_matched_referentiel"] += 1
        elif rid:
            key = "ref:" + rid
            self.stats["stops_matched_ref"] += 1
        else:
            key = self.geo_match(raw)
            if key:
                self.stats["stops_matched_geo"] += 1
            else:
                key = f"{op_id}:{raw['stop_id']}"
                self.stats["stops_unmatched"] += 1
        if key in self.stop_key_index:
            return self.stop_key_index[key]

        if gid:
            g = self.gares.gares[gid]
            lat, lon = (g["lat"], g["lon"]) if g["lat"] is not None else raw_coords(raw)
            s = {
                "id": g["uic"] or gid, "name": g["name"], "lat": lat, "lon": lon,
                "tz": g["tz"] or raw.get("stop_timezone") or agency_tz, "country": g["country"],
                "kind": g["kind"],
            }
            city = self.gares.villes.get(g["city"])
            if city:
                s.update({"city_key": "tn:" + city["id"], "city_name": city["name"],
                          "city_country": city["country"], "city_lat": city["lat"], "city_lon": city["lon"]})
            else:
                s.update({"city_key": key, "city_name": g["name"], "city_country": g["country"],
                          "city_lat": None, "city_lon": None})
        elif rid:
            row = self.ref.rows[rid]
            city_rid = self.ref.city_of(rid)
            city = self.ref.rows[city_rid]
            s = {
                "id": row["uic"] or f"TL{rid}", "name": row["name"],
                "lat": row["lat"] if row["lat"] is not None else raw_coords(raw)[0],
                "lon": row["lon"] if row["lon"] is not None else raw_coords(raw)[1],
                "tz": row["tz"] or raw.get("stop_timezone") or agency_tz,
                "country": row["country"],
                "city_key": "ref:" + city_rid, "city_name": city["name"], "city_country": city["country"],
                "city_lat": city["lat"], "city_lon": city["lon"],
            }
            # même ville que les gares de la base (pas de « Rennes » en double), au besoin sous un autre nom
            known = self.gares.city_named(city["name"], city["country"], s["lat"], s["lon"])
            if not known and city_rid != rid:
                # seulement pour une vraie ville de stations.csv (« Wien ») : une gare sans ville serait sinon
                # rattachée à la commune voisine la plus proche, pas forcément la sienne
                known = self.gares.city_near(city["country"], city["lat"], city["lon"])
                if known and (city["name"], known["name"]) not in self.city_renames:
                    self.city_renames.add((city["name"], known["name"]))
                    logging.info(f"   ville {city['name']} ({city['country']}) = {known['name']} de la base (même position)")
            if known:
                s.update({"city_key": "tn:" + known["id"], "city_name": known["name"],
                          "city_lat": known["lat"], "city_lon": known["lon"]})
        else:
            name = raw.get("stop_name", "") or raw["stop_id"]
            if name.isupper():
                name = name.title()
            s = {
                "id": key, "name": name,
                "lat": raw_coords(raw)[0], "lon": raw_coords(raw)[1],
                "tz": raw.get("stop_timezone") or agency_tz, "country": "",
                "city_key": key, "city_name": name, "city_country": "",
                "city_lat": None, "city_lon": None,
            }
        s["norm"] = normalize_name(s["name"])
        idx = len(self.stops)
        self.stops.append(s)
        self.stop_key_index[key] = idx
        return idx

    def geo_match(self, raw):
        """Arrêt inconnu du référentiel : fusion avec une gare existante proche et de nom proche."""
        lat, lon = raw_coords(raw)
        if lat is None or lon is None:
            return None
        norm = normalize_name(raw.get("stop_name", ""))
        tokens = set(norm.split())
        for key, idx in self.stop_key_index.items():
            s = self.stops[idx]
            if s["lat"] is None or abs(s["lat"] - lat) > 0.003 or abs(s["lon"] - lon) > 0.005:
                continue
            if haversine_km(lat, lon, s["lat"], s["lon"]) <= 0.25 and tokens & set(s["norm"].split()):
                return key
        return None

    # -- calendriers ---------------------------------------------------------

    def service_bits(self, z):
        bits = defaultdict(int)
        cal = read_gtfs(z, "calendar.txt")
        if cal is not None and len(cal):
            wd = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
            day_weekday = [d.weekday() for d in self.day_dates]
            day_str = [d.strftime("%Y%m%d") for d in self.day_dates]
            for r in cal.itertuples(index=False):
                r = r._asdict()
                flags = [r.get(w, "0") == "1" for w in wd]
                b = 0
                for i in range(NDAYS):
                    if r["start_date"] <= day_str[i] <= r["end_date"] and flags[day_weekday[i]]:
                        b |= 1 << i
                bits[r["service_id"]] |= b
        cd = read_gtfs(z, "calendar_dates.txt")
        if cd is not None and len(cd):
            if "exception_type" not in cd.columns:
                cd["exception_type"] = "1"
            for sid, d, ex in zip(cd["service_id"], cd["date"], cd["exception_type"]):
                i = self.day_index.get(d)
                if i is None:
                    continue
                if ex == "1":
                    bits[sid] |= 1 << i
                elif ex == "2":
                    bits[sid] &= ~(1 << i)
        return bits

    def prolonger(self, op_id, bits, trips) -> int:
        """Prolonge un flux qui s'arrête avant la fin de la fenêtre (voir PROLONGER_EXCLUS) : ajoute aux services
        (bits, modifié sur place) les jours suivants, copiés du dernier jour ordinaire de même jour de la semaine.
        Renvoie le masque des jours estimés (0 : rien de prolongé)."""
        if op_id in PROLONGER_EXCLUS:
            return 0
        counts = [0] * NDAYS  # trajets par jour
        for sid, n in trips["service_id"].value_counts().items():
            b = bits.get(sid, 0)
            while b:
                low = b & -b
                counts[low.bit_length() - 1] += n
                b ^= low
        last = max((i for i, c in enumerate(counts) if c), default=-1)
        if last >= NDAYS - 1 or last < PROLONGER_MIN_DAYS:
            return 0
        ref = {}  # jour de la semaine -> jour de référence
        for wd in range(7):
            # médiane sur toute la période connue : la fin d'un flux vendu à l'avance (Italo) n'a qu'une partie
            # des trains, elle ne doit pas servir de mesure
            cand = [i for i in range(last + 1) if self.day_dates[i].weekday() == wd and counts[i]]
            if cand:
                med = sorted(counts[i] for i in cand)[len(cand) // 2]
                ref[wd] = max(i for i in cand if counts[i] >= PROLONGER_RATIO * med)
        targets, est = defaultdict(int), 0  # jour de référence -> jours qui le copient
        for i in range(last + 1, NDAYS):
            r = ref.get(self.day_dates[i].weekday())
            if r is not None:
                targets[r] |= 1 << i
                est |= 1 << i
        for sid, b in bits.items():
            add = 0
            for r, m in targets.items():
                if b >> r & 1:
                    add |= m
            bits[sid] = b | add
        if est:
            self.stats[f"jours_estimes_{op_id}"] = bin(est).count("1")
            logging.info(f"  [{op_id}] horaires connus jusqu'au {self.day_dates[last]} : estimés ensuite jusqu'au "
                         f"{self.day_dates[-1]} (semaine type : "
                         f"{', '.join(str(self.day_dates[r]) for r in sorted(ref.values()))})")
        return est

    # -- horaires ------------------------------------------------------------

    def load_feed(self, op, path):
        op_id = op["id"].upper()
        op_idx = [o["id"].upper() for o in self.operators].index(op_id)
        z = zipfile.ZipFile(path)

        agency = read_gtfs(z, "agency.txt")
        agency_tz = agency["agency_timezone"].iloc[0]
        # code de contrat de gtfs.de devant le nom ("800759 DB Regio AG Bayern") : retiré aussi ici, pour les GTFS
        # allemands publiés avant la correction de GERMANY/ingest_de_gtfs.py
        self.agency_names = ({a: re.sub(r"^(?=[0-9A-Z]{0,5}\d)[0-9A-Z]{6}\s+", "", str(n))
                              for a, n in zip(agency["agency_id"], agency["agency_name"])}
                             if "agency_id" in agency.columns else {})
        tz_idx = self.intern(self.timezones, agency_tz)
        logging.info(f"  [{op_id}] fuseau agence : {agency_tz}")

        stops_df = read_gtfs(z, "stops.txt")
        raw_stops = {r["stop_id"]: r for r in stops_df.to_dict("records")}

        routes = read_gtfs(z, "routes.txt")
        route_info = {r["route_id"]: r for r in routes.to_dict("records")}
        trips = read_gtfs(z, "trips.txt")
        bits = self.service_bits(z)

        st = read_gtfs(z, "stop_times.txt")
        for c in ("pickup_type", "drop_off_type"):
            if c not in st.columns:
                st[c] = ""
        st["seq"] = st["stop_sequence"].astype(int)
        st = st.sort_values(["trip_id", "seq"], kind="stable")
        arr_all = parse_minutes(st["arrival_time"].where(st["arrival_time"] != "", st["departure_time"]))
        dep_all = parse_minutes(st["departure_time"].where(st["departure_time"] != "", st["arrival_time"]))
        no_pick = (st["pickup_type"] == "1").to_numpy()
        no_drop = (st["drop_off_type"] == "1").to_numpy()
        stop_ids = st["stop_id"].to_numpy()
        trip_ids = st["trip_id"].to_numpy()

        # arrêts publiés sans position : position de l'arrêt voisin le plus proche dans un trajet, pour
        # reconnaître la gare à son nom sans la confondre avec une homonyme lointaine
        hints = {}
        no_pos = {sid for sid in pd.unique(stop_ids) if raw_coords(raw_stops.get(sid, {}))[0] is None}
        if no_pos:
            for k in np.flatnonzero(pd.Series(stop_ids).isin(no_pos).to_numpy()):
                sid = stop_ids[k]
                if sid in hints:
                    continue
                for d in range(1, 15):
                    found = None
                    for j in (k - d, k + d):
                        if 0 <= j < len(stop_ids) and trip_ids[j] == trip_ids[k]:
                            c = raw_coords(raw_stops.get(stop_ids[j], {}))
                            if c[0] is not None:
                                found = c
                                break
                    if found:
                        hints[sid] = found
                        break

        # index canonique de chaque stop_id rencontré (None : arrêt sans position ni gare reconnue)
        canon = {}
        for sid in pd.unique(stop_ids):
            raw = raw_stops.get(sid, {"stop_id": sid})
            if sid in hints:
                raw = {**raw, "_hint": hints[sid]}
            canon[sid] = self.stop_for(op_id, raw, agency_tz)

        trip_meta = {r["trip_id"]: r for r in trips.to_dict("records")}
        feed_est = self.prolonger(op_id, bits, trips)
        bounds = np.flatnonzero(trip_ids[1:] != trip_ids[:-1]) + 1
        starts = np.concatenate([[0], bounds])
        ends = np.concatenate([bounds, [len(trip_ids)]])

        earlier = defaultdict(list)    # numéro -> trajets des flux précédents
        abroad = defaultdict(list)     # numéro -> (trajet, décalage en minutes) des flux d'un autre fuseau
        at_stop = defaultdict(list)    # gare -> (trajet, rang) des flux précédents (flux sans numéro)
        if op_id in DEDUP_AGAINST_EARLIER | DEDUP_BY_TIMES:
            same_clock = {i for i, tz in enumerate(self.timezones) if self.same_offsets(tz, agency_tz)}
            here = set(canon.values()) - {None}
            shifts = {i: self.tz_shift(tz, agency_tz) for i, tz in enumerate(self.timezones) if i not in same_clock}
            for t in self.trips.values():
                if t["op"] == op_idx:
                    continue
                if t["tz"] not in same_clock:
                    if op_id in DEDUP_AGAINST_EARLIER and t["number"] and shifts.get(t["tz"]) is not None:
                        abroad[number_key(t["number"])].append((t, shifts[t["tz"]]))
                    continue
                if op_id in DEDUP_AGAINST_EARLIER and t["number"]:
                    earlier[number_key(t["number"])].append(t)
                if op_id in DEDUP_BY_TIMES:
                    for i, s in enumerate(t["stops"][:-1]):
                        if s in here:
                            at_stop[s].append((t, i))

        if op_id == "SNCF":
            self.ter_marques = self.marques_ter(raw_stops, trip_meta, trip_ids, stop_ids, starts, ends)

        kept = 0
        for a, b in zip(starts, ends):
            tid = trip_ids[a]
            meta = trip_meta.get(tid)
            if meta is None:
                continue
            days = bits.get(meta["service_id"], 0)
            if not days:
                self.stats["trips_out_of_window"] += 1
                continue
            est = days & feed_est

            # suite d'arrêts canoniques (fusion des arrêts consécutifs identiques)
            seq_stops, seq_arr, seq_dep, seq_flags = [], [], [], []
            for k in range(a, b):
                s = canon[stop_ids[k]]
                if s is None:
                    continue
                f = (NO_PICKUP if no_pick[k] else 0) | (NO_DROPOFF if no_drop[k] else 0)
                if seq_stops and seq_stops[-1] == s:
                    seq_dep[-1] = int(dep_all[k])
                    seq_flags[-1] &= f
                    continue
                seq_stops.append(s)
                seq_arr.append(int(arr_all[k]))
                seq_dep.append(int(dep_all[k]))
                seq_flags.append(f)
            if len(seq_stops) < 2:
                continue
            # horaires monotones
            for i in range(len(seq_stops)):
                if i and seq_arr[i] < seq_dep[i - 1]:
                    seq_arr[i] = seq_dep[i - 1]
                if seq_dep[i] < seq_arr[i]:
                    seq_dep[i] = seq_arr[i]
            seq_flags[0] |= NO_DROPOFF
            seq_flags[-1] |= NO_PICKUP
            if all(f & NO_PICKUP for f in seq_flags[:-1]):
                continue

            route = route_info.get(meta["route_id"], {})
            number, ttype, checkin = self.trip_labels(op_id, meta, route, stop_ids[a])
            trip_op = self.trip_operator(op_id, op_idx, route)
            tol, miss = 0, 0
            others = earlier.get(number_key(number), ()) if number else ()
            if at_stop:
                tol, miss, seen, others = TIME_TOLERANCE, 1, set(), []
                for i, s in enumerate(seq_stops[:-1]):
                    for o, j in at_stop.get(s, ()):
                        if abs(o["dep"][j] - seq_dep[i]) <= tol and id(o) not in seen:
                            seen.add(id(o))
                            others.append(o)
            for o in others:
                if not o["days"] & days:
                    continue
                if covers(o["stops"], o["arr"], o["dep"], seq_stops, seq_arr, seq_dep, tol, miss):
                    # jours estimés de l'autre flux, publiés ici : le vrai horaire l'emporte
                    steal = days & ~est & o["est"]
                    o["days"] &= ~steal
                    o["est"] &= ~steal
                    days &= ~o["days"]  # déjà fourni par l'autre flux
                    number = number or o["number"]
                elif covers(seq_stops, seq_arr, seq_dep, o["stops"], o["arr"], o["dep"], tol, miss):
                    # l'autre flux n'en publie qu'une partie : on garde le trajet complet (sauf jours estimés ici
                    # que l'autre flux publie vraiment)
                    o["days"] &= ~(days & ~(est & ~o["est"]))
                    o["est"] &= o["days"]
                    number = number or o["number"]
                    self.stats[f"trips_{op_id}_replaced"] += 1
            # même train publié en entier à l'heure du pays voisin ; k : parti la veille dans l'autre flux
            for o, shift in abroad.get(number_key(number), ()) if number else ():
                for k in (0, 1):
                    late = shift - 1440 * k
                    if days & (o["days"] << k) and covers(o["stops"], [x + late for x in o["arr"]],
                                                          [x + late for x in o["dep"]], seq_stops, seq_arr, seq_dep,
                                                          TZ_TIME_TOLERANCE, TZ_MISSING_STOPS):
                        days &= ~(o["days"] << k)
            est &= days
            if not days:
                self.stats[f"trips_{op_id}_duplicates"] += 1
                continue
            # numline : le « numéro » n'est que la ligne (flux allemands sans numéros de train : "12N", "RE73"),
            # il ne peut pas servir à reconnaître le même train dans un autre flux
            numline = op_id == "DB_REGIO"
            if op_id == "DB" and not number:
                # gtfs.de ne publie pas les numéros de train : sans numéro repris d'un autre flux, la ligne
                # ("ICE 82", "IC 55"), comme pour le régional ("RE73"). Une catégorie seule ("EC") n'apprend rien.
                line = route.get("route_short_name", "").strip()
                if re.search(r"\d", line):
                    number = line
                    numline = True
                    self.stats["trips_DB_line_as_number"] += 1
            type_idx = self.intern(self.types, ttype)
            key = (trip_op, tuple(seq_stops), tuple(seq_flags), tuple(seq_arr), tuple(seq_dep), number, type_idx, checkin)
            t = self.trips.get(key)
            if t is None:
                self.trips[key] = {
                    "op": trip_op, "tz": tz_idx, "stops": seq_stops, "flags": seq_flags,
                    "arr": seq_arr, "dep": seq_dep, "number": number, "type": type_idx,
                    "checkin": checkin, "days": days, "est": est, "feed": op_idx, "numline": numline,
                }
            else:
                merge_days(t, days, est)
                self.stats["trips_merged"] += 1
            kept += 1
            if trip_op != op_idx:
                self.stats[f"trips_{op_id}_to_{(self.operators + self.extra_operators)[trip_op]['id'].upper()}"] += 1
        if earlier or at_stop:
            self.trips = {k: t for k, t in self.trips.items() if t["days"]}
        self.stats[f"trips_{op_id}"] = kept
        logging.info(f"  [{op_id}] {kept} trajets retenus")

    def same_offsets(self, tz_a, tz_b):
        """Deux fuseaux à la même heure locale sur toute la fenêtre (ex. Europe/Paris et Europe/Brussels)."""
        a, b = ZoneInfo(tz_a), ZoneInfo(tz_b)
        days = (datetime(d.year, d.month, d.day, 12) for d in self.day_dates)
        return all(a.utcoffset(d) == b.utcoffset(d) for d in days)

    def tz_shift(self, tz_a, tz_b):
        """Minutes à ajouter à une heure de tz_a pour l'heure de tz_b ; None si l'écart change dans la fenêtre."""
        a, b = ZoneInfo(tz_a), ZoneInfo(tz_b)
        days = [datetime(d.year, d.month, d.day, 12) for d in self.day_dates]
        shifts = {(b.utcoffset(d) - a.utcoffset(d)).total_seconds() / 60 for d in days}
        return int(shifts.pop()) if len(shifts) == 1 else None

    def trip_operator(self, op_id: str, op_idx: int, route: dict) -> int:
        """Opérateur d'un trajet : pour les flux allemands et tchèque, sa vraie compagnie (AGENCY_OPERATOR), sinon
        le flux. Une compagnie dont le flux est désactivé dans operators.json reste dans le flux d'origine."""
        if op_id not in AGENCY_OPERATOR:
            return op_idx
        target = AGENCY_OPERATOR[op_id].get(self.agency_names.get(route.get("agency_id", ""), ""))
        ids = [o["id"].upper() for o in self.operators]
        if not target:
            return op_idx
        if target in ids:
            return ids.index(target)
        if target not in EXTRA_OPERATORS:
            return op_idx
        extra = [o["id"] for o in self.extra_operators]
        if target not in extra:
            self.extra_operators.append({"id": target, "name": EXTRA_OPERATORS[target]})
            extra.append(target)
        return len(self.operators) + extra.index(target)

    @staticmethod
    def marques_ter(raw_stops, trip_meta, trip_ids, stop_ids, starts, ends) -> dict:
        """{trajet TER: marque de sa région} : la même pour toute une ligne, absente si aucune région n'est nette."""
        path = os.path.join(REFERENTIEL_DIR, "regions_ter.csv")
        if not os.path.exists(path):
            logging.warning("  [SNCF] regions_ter.csv absent : TER sans marque régionale")
            return {}
        gares = pd.read_csv(path, sep=";", dtype={"uic": str})
        by_uic = dict(zip(gares["uic"], gares["region"]))
        lats, lons, regions = gares["lat"].to_numpy(), gares["lon"].to_numpy(), gares["region"].to_numpy()

        def region(sid):
            uic = sid[-8:]
            if uic in by_uic or not uic.startswith("87"):
                return by_uic.get(uic)  # gare étrangère : aucune région
            lat, lon = raw_coords(raw_stops.get(sid, {}))
            if lat is None:
                return None
            km = np.hypot((lats - lat) * 111.2, (lons - lon) * 111.2 * math.cos(math.radians(lat)))
            return regions[km.argmin()] if km.min() <= TER_VOISINE_MAX_KM else None

        stop_region = {sid: region(sid) for sid in pd.unique(stop_ids) if " TER-" in sid}
        lines, trips = defaultdict(lambda: defaultdict(int)), {}
        for a, b in zip(starts, ends):
            meta = trip_meta.get(trip_ids[a])
            if meta is None or " TER-" not in stop_ids[a]:
                continue
            trips[trip_ids[a]] = (meta["route_id"], a, b)
            for sid in stop_ids[a:b]:
                if stop_region.get(sid) in TER_MARQUES:
                    lines[meta["route_id"]][stop_region[sid]] += 1
        marques = {}
        for rid, counts in lines.items():
            best = max(counts, key=counts.get)
            if counts[best] >= TER_PART_MIN * sum(counts.values()):
                marques[rid] = TER_MARQUES[best]
        out = {}
        for tid, (rid, a, b) in trips.items():
            uics = {sid[-8:] for sid in stop_ids[a:b]}
            liaison = next((m for gares_liaison, m in TER_LIAISONS if gares_liaison <= uics), None)
            if liaison or rid in marques:
                out[tid] = liaison or marques[rid]
        logging.info(f"  [SNCF] {len(out)} TER sur {len(trips)} à la marque de leur région")
        return out

    def trip_labels(self, op_id, meta, route, first_stop_id):
        checkin = 0
        if op_id == "SNCF":
            number = meta.get("trip_headsign", "")
            m = re.match(r"StopPoint:OCE(.*)-\d+$", first_stop_id)
            ttype = SNCF_TYPES.get(m.group(1), f"SNCF {m.group(1)}") if m else "SNCF Train"
            # OUIGO Train Classique (trains 40xx, lignes classiques vers Paris Austerlitz / Bercy) :
            # type à part, que le moteur ne compte pas comme grande vitesse
            if m and m.group(1) == "OUIGO" and re.fullmatch(r"40\d\d", number):
                ttype = "SNCF OUIGO Train Classique"
            if ttype in ("SNCF TER", "SNCF Car TER"):
                ttype = f"{ttype} {self.ter_marques.get(meta['trip_id'], '')}".strip()
        elif op_id == "RENFE":
            number = meta.get("trip_short_name", "")
            number = str(int(number)) if number.isdigit() else number
            rs = route.get("route_short_name", "")
            ttype = RENFE_TYPES.get(rs.upper(), f"Renfe {rs}" if rs else "Renfe Train")
        elif op_id == "EUROSTAR":
            number = meta.get("trip_short_name", "") or meta["trip_id"].split("-")[0]
            ttype = "Eurostar"
            try:
                checkin = int(route.get("checkin_duration", "0") or 0) // 60
            except ValueError:
                checkin = 0
        elif op_id == "NATIONAL_RAIL":
            # un seul flux pour toutes les compagnies britanniques : le type est la compagnie
            number = meta.get("trip_short_name", "")
            route_type = route.get("route_type", "2")
            if route_type == "3":
                ttype = "Bus"
            elif route_type == "4":
                ttype = "Ferry"
            else:
                ttype = self.agency_names.get(route.get("agency_id", ""), "UK National Rail")
        elif op_id == "IRYO":
            number, ttype = meta.get("trip_short_name", ""), "Iryo"
        elif op_id == "EUROPEAN_SLEEPER":
            # trip_id "ES-400-2026-09-13" (un trajet par date) -> train "400"
            m = re.match(r"ES-(\d+)", meta["trip_id"]) or re.match(r"ES-(\d+)", meta["route_id"])
            number = m.group(1) if m else meta["trip_id"]
            ttype = "European Sleeper"
        elif op_id == "TRAVELSKI":
            # GTFS communautaire : pas de numéro de train publié (trip_id "TNE-PAZ-OUT-v1")
            number = meta.get("trip_short_name", "")
            ttype = "Travelski Night Express"
        elif op_id == "ZOU":
            # Transdev Rail Sud Intermétropole (Marseille - Toulon - Nice) : trip_short_name = numéro du train
            number = meta.get("trip_short_name", "")
            ttype = "ZOU! Intermétropole"
        elif op_id == "TRENITALIA":
            # trip_short_name = numéro commercial (ServiceJourney.Name), catégorie = PublicCode de la Line
            number = meta.get("trip_short_name", "")
            rs = route.get("route_short_name", "")
            ttype = TRENITALIA_TYPES.get(rs.upper(), f"Trenitalia {route.get('route_long_name', 'Train')}" if route.get('route_long_name') else "Trenitalia Train")
        elif op_id == "ITALO":
            number = meta.get("trip_short_name", "")
            rs = route.get("route_short_name", "")
            long_name = route.get("route_long_name", "") or "Italo Train"
            # Si le nom commence par un chiffre (code NeTEx comme "8993_#3"), utiliser "Italo"
            ttype = "Italo Train" if long_name and long_name[0].isdigit() else f"Italo {long_name}"
        elif op_id == "CP":
            number = meta.get("trip_short_name", "")
            rs = route.get("route_short_name", "")
            ttype = CP_TYPES.get(rs.upper(), f"CP {route.get('route_long_name', 'Train')}" if route.get('route_long_name') else "CP Train")
        elif op_id == "OUIGO_ES":
            number = meta.get("trip_short_name", "")
            ttype = "Ouigo España"
        elif op_id == "SWISS":
            # Include route type (IC, RE, S-Bahn) in the train number
            rs = route.get("route_short_name", "")
            trip_num = meta.get("trip_short_name", "")
            number = f"{rs} {trip_num}".strip() if rs and trip_num else (trip_num or rs)
            ttype = "SBB"  # Generic SBB logo for all Swiss trains
        elif op_id == "DB":
            # pas de numéro de train dans le flux (repris d'un autre flux si le trajet y figure)
            number = meta.get("trip_short_name", "")
            cat = (route.get("route_short_name", "").split() or ["Train"])[0].upper()
            brand = DB_BRANDS.get(self.agency_names.get(route.get("agency_id", ""), ""), "DB")
            if brand == "SNCF" and cat in ("ICE", "TGV"):
                ttype = SNCF_TYPES["ICE"]  # trains franco-allemands : même libellé que le flux SNCF
            else:
                ttype = f"{brand} {DB_CATEGORIES.get(cat, cat.title())}"
        elif op_id == "DB_REGIO":
            # pas de numéro de train : la ligne ("RE 1", "S5") est l'identifiant affiché par la DB
            line = route.get("route_short_name", "").strip()
            m = re.match(r"[A-Za-z]+", line)
            cat = m.group(0).upper() if m else ""
            number = line
            agency = self.agency_names.get(route.get("agency_id", ""), "")
            if re.fullmatch(r"\d+N", line):  # ligne de nuit (91N : Nightjet Hambourg - Vienne)
                label = "Nightjet" if agency == "ÖBB" else "EuroNight"
            elif line.isdigit() and agency.startswith("DB Fernverkehr"):
                label = "Fernverkehr"  # ligne grandes lignes de la DB (27 : EuroCity Hambourg - Prague)
            elif cat == "DRF":
                label = ""  # train à réservation d'une compagnie (WESTbahn, LEO Express, Autozug) : sa marque seule
            else:  # ligne sans lettres (ÖBB 51 Simbach - Wels, SBB 75) : train régional
                label = DB_REGIO_TYPES.get(cat) or ("Regionalzug" if line.isdigit() else "Train régional")
            # type "<marque> <produit>" comme les grandes lignes ("HLB Regionalbahn", "ÖBB Railjet Xpress") :
            # le logo du front dépend de la marque ; types déjà connus du front pour les autres flux
            if agency == "EUROSTAR":
                ttype = "Eurostar"
            elif agency == "European Sleeper":
                ttype = "European Sleeper"
            elif agency == "SNCF":
                # TER transfrontaliers, ou ICE / TGV franco-allemands (lignes DB 82, 83, 84)
                ttype = SNCF_TYPES["Train TER"] if cat == "TER" else "DB SNCF en coopération"
            else:
                ttype = f"{DB_BRANDS.get(agency) or de_regio_brand(agency)} {label}".strip()
        elif op_id == "OBB":
            number = meta.get("trip_short_name", "")  # "RJ 658"
            cat = (number.split() or [""])[0].upper()
            agency = self.agency_names.get(route.get("agency_id", ""), "")
            if cat == "CAT":
                ttype = "City Airport Train"
            else:
                ttype = f"{OBB_BRANDS.get(agency, 'ÖBB')} {OBB_CATEGORIES.get(cat, 'Train')}"
        elif op_id == "CD":
            number = meta.get("trip_short_name", "")  # "SC 516", "rj 578"
            cat = (number.split() or [""])[0]
            brand = cd_brand(self.agency_names.get(route.get("agency_id", ""), ""))
            label = CD_CATEGORIES.get(cat, "Vlak")
            # produit qui porte le nom de la compagnie ("RJ" de RegioJet, "LE", "ES") : la marque seule
            ttype = brand if label == brand else f"{brand} {label}"
        elif op_id == "PKP":
            number = meta.get("trip_short_name", "")  # "EIP 5406", "R3 19488"
            agency = self.agency_names.get(route.get("agency_id", ""), "")
            brand = PL_BRANDS.get(agency, agency) or "PKP Intercity"
            label = pl_label(meta.get("route_desc", ""), route)
            # produit qui porte le nom de la compagnie (RegioJet, Leo Express) : la marque seule
            ttype = brand if label == brand else f"{brand} {label}"
        elif op_id == "ZSSK":
            number = meta.get("trip_short_name", "")  # "EC 120", "rj 1033"
            cat = (number.split() or [""])[0]
            agency = self.agency_names.get(route.get("agency_id", ""), "")
            brand = SK_CATEGORY_BRANDS.get(cat) or SK_BRANDS.get(agency, "ZSSK")
            # NAD : bus de remplacement d'un train
            label = "Bus" if route.get("route_long_name") == "NAD" else SK_CATEGORIES.get(cat, "Vlak")
            ttype = brand if label == brand else f"{brand} {label}"
        elif op_id == "MAV":
            number = meta.get("trip_short_name", "")  # "IC 950", "Gy 822"
            brand = HU_BRANDS.get(self.agency_names.get(route.get("agency_id", ""), ""), "MÁV")
            ttype = f"{brand} {HU_CATEGORIES.get(meta.get('route_desc', ''), 'Vonat')}"
        elif op_id in BALKAN_BRANDS:
            number = meta.get("trip_short_name", "")  # "1840" ; vide pour un bus de remplacement
            label = "Bus" if route.get("route_type") == "3" else "Vlak"
            ttype = f"{BALKAN_BRANDS[op_id]} {label}"
        elif op_id in ("LTG_LINK", "VIVI", "ELRON", "CFL", "VR", "CFR", "SRBIJAVOZ", "ZPCG", "BDZ", "MZT", "HELLENIC_TRAIN", "VY", "SJ"):
            # BALTICS/ingest_baltics_gtfs.py : type dans route_desc ("LTG Link", "Vivi", "Elron"), numéro dans
            # trip_short_name (Elron : la ligne, "R12"). Même forme : BALKANS/ingest_balkans_gtfs.py ("Srbija Voz
            # InterCity", "ŽPCG"), NORTH_MACEDONIA/ingest_mk_gtfs.py ("MŽT"), GREECE/ingest_gr_pdf.py
            # ("Hellenic Train", "Hellenic Train Bus" pour les cars de remplacement, numéro "C634"),
            # NORWAY/ingest_no_gtfs.py ("Vy Fjerntog", "SJ Nord Buss for tog"), SWEDEN/ingest_se_gtfs.py ("SJ Snabbtåg"),
            # LUXEMBOURG/ingest_lu_gtfs.py ("CFL Regional-Express", numéro "3812"), FINLAND/ingest_fi_gtfs.py ("VR Pendolino",
            # numéro "S 946")
            number = meta.get("trip_short_name", "")
            ttype = meta.get("route_desc", "") or route.get("route_desc", "") or op_id
        elif op_id == "DSB":
            # DENMARK/ingest_dk_gtfs.py : type dans route_desc ("DSB InterCity", "Öresundståg"), numéro sans zéros
            number = meta.get("trip_short_name", "")
            ttype = meta.get("route_desc", "") or route.get("route_desc", "") or "DSB Train"
        elif op_id == "IRISH_RAIL":
            number = meta.get("trip_short_name", "")  # "A101"
            ttype = IE_TYPES.get(meta.get("route_desc", ""), "Irish Rail Train")
        elif op_id in FERRY_TYPES:
            # ferries (FERRIES/ingest_ferries.py) : pas de numéro de traversée publié ; enregistrement des
            # passagers à pied clos avant le départ
            number = ""
            ttype = FERRY_TYPES[op_id]
            checkin = FERRY_CHECKIN_MIN
        elif op_id in EUROPE_FERRIES:
            number = ""
            ttype, checkin = EUROPE_FERRIES[op_id]
        elif op_id == "NI_RAILWAYS":
            # TransXChange converti (NORTHERN_IRELAND/ingest_nir_txc.py) : aucun numéro de train publié
            number = ""
            ttype = "NI Railways"
        elif op_id == "FLIXTRAIN":
            number = meta.get("trip_short_name", "") or route.get("route_id", "")  # ligne FLX10...
            ttype = "FlixTrain"
        elif op_id == "FLIXBUS":
            # FLIXBUS/ingest_flixbus_gtfs.py : pas de numéro de course, la ligne (« N850 ») en tient lieu.
            # Le type « FlixBus » est celui que l'API écarte sans include_bus=1 (Europe/engine.go, busTypes)
            number = route.get("route_short_name", "") or meta.get("trip_short_name", "")
            ttype = "FlixBus"
        elif op_id == "PACO":
            # PACO/ingest_paco_gtfs.py : trip_short_name = numéro de course (« 20012 »). Le type « PACO » est, comme
            # « FlixBus », un car longue distance que l'API écarte sans include_bus=1 (Europe/engine.go, busTypeNames)
            number = meta.get("trip_short_name", "")
            ttype = "PACO"
        elif op_id == "ALSA":
            # ALSA/ingest_alsa_gtfs.py : pas de numéro de course, la ligne (« ALSA - S Mad-Bil ») en tient lieu, sans
            # « ALSA - ». Car longue distance que l'API écarte sans include_bus=1 (Europe/engine.go, busTypeNames)
            number = re.sub(r"^ALSA\s*-\s*", "", route.get("route_short_name", ""))
            ttype = "ALSA"
        elif op_id in ("ZOU_EXPRESS", "CARS_REGION_EXPRESS"):
            # CARS_REGIONAUX/ingest_cars_regionaux.py : la ligne (« 51 », « X73 ») tient lieu de numéro. Cars que
            # l'API écarte sans include_bus=1 (Europe/engine.go, busTypeNames)
            number = route.get("route_short_name", "") or meta.get("trip_short_name", "")
            ttype = "ZOU! Express" if op_id == "ZOU_EXPRESS" else "Cars Région Express"
        elif op_id in UK_COACH_TYPES:
            # UK_COACH/ingest_uk_coach.py (BODS) : pas de numéro de course, la ligne (« 025 », « M90 ») en tient lieu.
            # Cars que l'API écarte sans include_bus=1 (Europe/engine.go, busTypeNames)
            number = route.get("route_short_name", "")
            ttype = UK_COACH_TYPES[op_id]
        elif op_id in EUROPE_COACH_TYPES:
            # CARS_EUROPE/ingest_cars_europe.py : pas de numéro de course, la ligne (« X1 », « NW400 ») en tient lieu
            number = route.get("route_short_name", "")
            ttype = EUROPE_COACH_TYPES[op_id]
        elif op_id in REGION_COACH_TYPES:
            # CARS_REGIONS/ingest_cars_regions.py : la ligne (« 201 », « P01 ») tient lieu de numéro
            number = route.get("route_short_name", "")
            ttype = REGION_COACH_TYPES[op_id]
        elif op_id == "SNCB":
            # trip_short_name = numéro commercial, route_short_name = catégorie (IC, L, P, S1..., EC...)
            number = meta.get("trip_short_name", "")
            rs = route.get("route_short_name", "").upper()
            cat = "S" if re.fullmatch(r"S\d+", rs) else rs
            ttype = SNCB_TYPES.get(cat, f"SNCB {rs}" if rs else "SNCB Train")
        else:
            number = meta.get("trip_short_name", "") or meta.get("trip_headsign", "")
            ttype = route.get("route_short_name", "") or route.get("route_long_name", "") or op_id
        return number, ttype, checkin

    # -- routes RAPTOR -------------------------------------------------------

    def join_border_trips(self):
        """Recolle les trains coupés entre deux flux à la frontière : le railjet Praha - Wien est « rj 55 » Praha ->
        Břeclav dans le flux tchèque, puis « RJ 55 » Břeclav -> Wien dans le flux ÖBB. Sans cela, le site propose
        une correspondance à Břeclav dans le même train. Trajet A d'un flux qui finit à la gare où repart, sous le
        même numéro, un trajet B d'un autre flux, 0 à BORDER_JOIN_MAX_MIN minutes plus tard (fuseaux
        différents : BORDER_JOIN_TZ_MAX_MIN, horaires de B convertis dans le fuseau de A) : un seul trajet, ses jours communs ; A et B gardent seuls leurs autres jours. Le trajet recollé
        garde la compagnie et le type de A (départ). Plusieurs passages : un Nightjet peut traverser trois flux."""
        joined = 0
        for _ in range(3):
            starts = defaultdict(list)  # (gare de départ, numéro) -> trajets
            for t in self.trips.values():
                if t["number"] and t["days"]:
                    starts[(t["stops"][0], number_key(t["number"]))].append(t)
            new = []
            for a in list(self.trips.values()):
                if not a["number"] or not a["days"]:
                    continue
                for b in starts.get((a["stops"][-1], number_key(a["number"])), ()):
                    if b is a or b["feed"] == a["feed"] or not b["days"] or not a["days"]:
                        continue
                    if len(a["stops"]) > 1 and len(b["stops"]) > 1 and a["stops"][-2] == b["stops"][1]:
                        continue  # demi-tour : deux trains distincts
                    late = self.tz_shift(self.timezones[b["tz"]], self.timezones[a["tz"]]) if a["tz"] != b["tz"] else 0
                    if late is None:
                        continue
                    # B part le même jour que A arrive à la frontière, ou le lendemain (A arrive après minuit)
                    k = max(0, round((a["arr"][-1] - b["dep"][0] - late) / 1440))
                    gap = b["dep"][0] + late + 1440 * k - a["arr"][-1]
                    if not 0 <= gap <= (BORDER_JOIN_TZ_MAX_MIN if late else BORDER_JOIN_MAX_MIN):
                        continue
                    common = a["days"] & (b["days"] >> k)
                    if not common:
                        continue
                    shift = 1440 * k + late
                    new.append({
                        **a, "days": common, "est": (a.get("est", 0) | (b.get("est", 0) >> k)) & common,
                        "stops": a["stops"] + b["stops"][1:],
                        # gare de jonction : montée et descente permises (terminus de A, origine de B)
                        "flags": a["flags"][:-1] + [0] + b["flags"][1:],
                        "arr": a["arr"] + [x + shift for x in b["arr"][1:]],
                        "dep": a["dep"][:-1] + [x + shift for x in b["dep"]],
                    })
                    a["days"] &= ~common
                    b["days"] &= ~(common << k)
                    a["est"] = a.get("est", 0) & a["days"]
                    b["est"] = b.get("est", 0) & b["days"]
                    joined += 1
            if not new:
                break
            for t in new:
                key = (t["op"], tuple(t["stops"]), tuple(t["flags"]), tuple(t["arr"]), tuple(t["dep"]), t["number"],
                       t["type"], t["checkin"])
                if key in self.trips:
                    merge_days(self.trips[key], t["days"], t["est"])
                else:
                    self.trips[key] = t
            self.trips = {k: t for k, t in self.trips.items() if t["days"]}
        self.stats["trips_joined_at_border"] = joined
        logging.info(f"🔗 {joined} trains recollés à la frontière entre deux flux")

    def join_overlapping_trips(self):
        """Recolle un train publié en morceaux qui se chevauchent dans deux flux. Le Zurich - Prague de nuit est
        « EC 459 » Zürich HB -> Basel Bad Bf dans le flux suisse, la ligne « 12N » Basel SBB -> Děčín (sans numéro)
        dans le flux allemand, puis « EC 459 » Bad Schandau -> Praha dans le flux tchèque : les morceaux ne se
        touchent pas à une gare, ils partagent les dernières gares de l'un et les premières de l'autre.

        A (un flux) et B (un autre flux) sont le même train quand les OVERLAP_JOIN_MIN_STOPS dernières gares de A
        ou plus sont les premières de B, aux mêmes heures à OVERLAP_JOIN_TOL_MIN près, et que B continue au-delà de
        A (sans demi-tour). Deux vrais numéros différents (EC 459, ICE 1001) : deux trains distincts, pas de
        recollage ; une ligne allemande ("12N", numline) ne compte pas comme numéro. Un morceau peut se recoller
        à plusieurs suites (voitures directes d'un train de nuit vers deux destinations).
        Le chevauchement doit se trouver à une frontière (un flux s'arrête peu après la sienne) : les gares
        communes, la gare de A juste avant et celle de B juste après sont dans au moins deux pays. Sans cela, deux
        trains qui se suivent en ville (RE Kiel -> Hamburg Hbf et ICE Hamburg -> Praha, mêmes minutes à Hamburg
        Dammtor puis Hamburg Hbf) seraient recollés à tort.
        Le trajet recollé prend la compagnie et le type du plus long morceau, le premier vrai numéro des deux."""
        tol = OVERLAP_JOIN_TOL_MIN
        joined, samples = 0, []
        done = set()                 # paires (A, B) déjà recollées
        consumed = defaultdict(int)  # id(trajet) -> jours repris dans un trajet recollé
        pieces = {}                  # id(trajet) -> trajet
        for _ in range(3):
            starts = defaultdict(list)  # (1re gare, 2e gare) -> trajets
            for t in self.trips.values():
                if t["days"] and len(t["stops"]) > OVERLAP_JOIN_MIN_STOPS:
                    starts[(t["stops"][0], t["stops"][1])].append(t)
            new = []
            for a in list(self.trips.values()):
                n = len(a["stops"])
                if not a["days"] or n <= OVERLAP_JOIN_MIN_STOPS:
                    continue
                for k in range(min(n - 1, 12), OVERLAP_JOIN_MIN_STOPS - 1, -1):
                    i0 = n - k
                    for b in starts.get((a["stops"][i0], a["stops"][i0 + 1]), ()):
                        if b is a or b["feed"] == a["feed"] or not b["days"] or len(b["stops"]) <= k:
                            continue
                        if (id(a), id(b)) in done:
                            continue
                        if b["stops"][:k] != a["stops"][i0:]:
                            continue
                        if b["stops"][k] in a["stops"]:
                            continue  # demi-tour ou boucle : pas la suite de A
                        zone = a["stops"][i0 - 1:] + [b["stops"][k]]
                        if len({self.stops[s]["country"] for s in zone} - {"", None}) < 2:
                            continue  # pas à une frontière
                        na = "" if a.get("numline") else a["number"]
                        nb = "" if b.get("numline") else b["number"]
                        if na and nb and number_key(na) != number_key(nb):
                            continue
                        if a["tz"] != b["tz"] and not self.same_offsets(self.timezones[a["tz"]], self.timezones[b["tz"]]):
                            continue
                        # B part le même jour que A passe à la 1re gare commune, ou le lendemain (après minuit)
                        d = max(0, round((a["dep"][i0] - b["dep"][0]) / 1440))
                        shift = 1440 * d
                        if any(abs(a["dep"][i0 + j] - (b["dep"][j] + shift)) > tol and
                               abs(a["arr"][i0 + j] - (b["arr"][j] + shift)) > tol for j in range(k)):
                            continue
                        common = a["days"] & (b["days"] >> d)
                        if not common:
                            continue
                        done.add((id(a), id(b)))
                        main = a if n >= len(b["stops"]) else b
                        flags = a["flags"][:i0] + [a["flags"][i0 + j] & b["flags"][j] for j in range(k)] + b["flags"][k:]
                        flags[-1] |= NO_PICKUP
                        arr = a["arr"] + [x + shift for x in b["arr"][k:]]
                        dep = a["dep"][:i0] + [max(a["arr"][i0 + j], b["dep"][j] + shift) for j in range(k)] + \
                            [x + shift for x in b["dep"][k:]]
                        new.append({**main, "days": common,
                                    "est": (a.get("est", 0) | (b.get("est", 0) >> d)) & common,
                                    "stops": a["stops"] + b["stops"][k:], "flags": flags,
                                    "arr": arr, "dep": dep, "tz": a["tz"], "number": na or nb or main["number"],
                                    "numline": not (na or nb), "feed": a["feed"]})
                        consumed[id(a)] |= common
                        consumed[id(b)] |= common << d
                        pieces[id(a)], pieces[id(b)] = a, b
                        joined += 1
                        if len(samples) < 400:
                            samples.append({
                                "depart": self.stops[a["stops"][0]]["name"],
                                "arrivee": self.stops[b["stops"][-1]]["name"],
                                "a": f'{self.types[a["type"]]} {a["number"]}'.strip(),
                                "b": f'{self.types[b["type"]]} {b["number"]}'.strip(),
                                "gares_communes": [self.stops[s]["name"] for s in b["stops"][:k]],
                                "jours": bin(common).count("1"),
                            })
            if not new:
                break
            for t in new:
                key = (t["op"], tuple(t["stops"]), tuple(t["flags"]), tuple(t["arr"]), tuple(t["dep"]), t["number"],
                       t["type"], t["checkin"])
                if key in self.trips:
                    merge_days(self.trips[key], t["days"], t["est"])
                else:
                    self.trips[key] = t
        # morceaux repris dans un trajet recollé : retirés ces jours-là (un morceau recollé lui-même recollé à
        # un passage suivant disparaît aussi, seul le trajet complet reste)
        for i, days in consumed.items():
            pieces[i]["days"] &= ~days
            pieces[i]["est"] = pieces[i].get("est", 0) & pieces[i]["days"]
        self.trips = {k: t for k, t in self.trips.items() if t["days"]}
        self.stats["trips_joined_overlap"] = joined
        self.recollages = samples
        logging.info(f"🔗 {joined} trains recollés sur des gares communes entre deux flux")

    def report_suspect_cuts(self, limit: int = 300):
        """Trains peut-être encore coupés entre deux flux (recollages_report.json, à vérifier à la main) : un
        trajet A finit à une gare d'où repart, 0 à 5 minutes plus tard, un trajet B d'un autre flux qui continue
        dans la même direction, la frontière passée à cette gare (gare de A juste avant et de B juste après dans
        deux pays), chacun sur au moins 50 km, sans que les numéros permettent de les recoller."""
        starts = defaultdict(list)
        for t in self.trips.values():
            if t["days"]:
                starts[t["stops"][0]].append(t)
        out = []
        for a in self.trips.values():
            if not a["days"] or len(a["stops"]) < 3:
                continue
            end = a["stops"][-1]
            for b in starts.get(end, ()):
                if b["feed"] == a["feed"] or len(b["stops"]) < 3 or b["stops"][1] in a["stops"]:
                    continue
                d = max(0, round((a["arr"][-1] - b["dep"][0]) / 1440))
                gap = b["dep"][0] + 1440 * d - a["arr"][-1]
                if not 0 <= gap <= 5 or not a["days"] & (b["days"] >> d):
                    continue
                s0, s1 = self.stops[a["stops"][0]], self.stops[b["stops"][-1]]
                if self.stops[a["stops"][-2]]["country"] == self.stops[b["stops"][1]]["country"]:
                    continue  # la coupure n'est pas à une frontière : vraie correspondance
                se = self.stops[end]
                if min(haversine_km(s0["lat"] or 0, s0["lon"] or 0, se["lat"] or 0, se["lon"] or 0),
                       haversine_km(se["lat"] or 0, se["lon"] or 0, s1["lat"] or 0, s1["lon"] or 0)) < 50:
                    continue  # train de proximité d'un côté ou de l'autre
                km = haversine_km(s0["lat"] or 0, s0["lon"] or 0, s1["lat"] or 0, s1["lon"] or 0)
                out.append({
                    "km": round(km), "gare": self.stops[end]["name"], "attente_min": gap,
                    "a": f'{self.types[a["type"]]} {a["number"]}'.strip() + f' ({s0["name"]} ->)',
                    "b": f'{self.types[b["type"]]} {b["number"]}'.strip() + f' (-> {s1["name"]})',
                })
        seen, uniq = set(), []
        for x in sorted(out, key=lambda x: -x["km"]):
            k = (x["a"], x["b"], x["gare"])
            if k not in seen:
                seen.add(k)
                uniq.append(x)
        self.stats["suspect_cuts"] = len(uniq)
        try:
            with open(RECOLLAGES_PATH, "w", encoding="utf-8") as f:
                json.dump({"recolles_sur_gares_communes": getattr(self, "recollages", []),
                           "a_verifier": uniq[:limit]}, f, ensure_ascii=False, indent=1)
            logging.info(f"🔎 {len(uniq)} trains peut-être encore coupés entre deux flux : {RECOLLAGES_PATH}")
        except OSError as e:
            logging.warning(f"⚠️ {RECOLLAGES_PATH} non écrit ({e})")

    def build_routes(self):
        """Regroupe les trajets par (suite d'arrêts, règles montée/descente, fuseau, enregistrement)
        puis découpe chaque groupe pour qu'aucun trajet n'en dépasse un autre (condition RAPTOR)."""
        groups = defaultdict(list)
        for t in self.trips.values():
            groups[(t["tz"], t["checkin"], tuple(t["stops"]), tuple(t["flags"]))].append(t)

        routes = []
        for (tz, checkin, stops, flags), trips in groups.items():
            trips.sort(key=lambda t: (t["dep"][0], t["arr"][-1]))
            subs = []  # chaque sous-route : liste de trajets FIFO
            for t in trips:
                for sub in subs:
                    last = sub[-1]
                    if all(t["dep"][i] >= last["dep"][i] and t["arr"][i] >= last["arr"][i] for i in range(len(stops))):
                        sub.append(t)
                        break
                else:
                    subs.append([t])
            for sub in subs:
                routes.append({"tz": tz, "checkin": checkin, "stops": list(stops), "flags": list(flags), "trips": sub})
        self.stats["routes"] = len(routes)
        self.stats["trips"] = len(self.trips)
        return routes

    # -- correspondances -----------------------------------------------------

    def build_footpaths(self, used):
        n = len(self.stops)
        paths = defaultdict(dict)

        def add(a, b, minutes):
            if a == b:
                return
            if minutes < paths[a].get(b, 10**9):
                paths[a][b] = minutes
                paths[b][a] = minutes

        # grille de 0.02° pour trouver les gares proches
        grid = defaultdict(list)
        for i in range(n):
            s = self.stops[i]
            if used[i] and s["lat"] is not None:
                grid[(int(s["lat"] / 0.02), int(s["lon"] / 0.02))].append(i)
        for i in range(n):
            s = self.stops[i]
            if not used[i] or s["lat"] is None:
                continue
            gy, gx = int(s["lat"] / 0.02), int(s["lon"] / 0.02)
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    for j in grid.get((gy + dy, gx + dx), ()):
                        if j <= i:
                            continue
                        o = self.stops[j]
                        d = haversine_km(s["lat"], s["lon"], o["lat"], o["lon"])
                        if d <= WALK_MAX_KM:
                            add(i, j, math.ceil(5 + d * 1.25 / 4.5 * 60))

        by_city = defaultdict(list)
        for i in range(n):
            if used[i]:
                by_city[self.stops[i]["city_key"]].append(i)
        for members in by_city.values():
            for x in range(len(members)):
                for y in range(x + 1, len(members)):
                    a, b = self.stops[members[x]], self.stops[members[y]]
                    if a["lat"] is None or b["lat"] is None:
                        continue
                    d = haversine_km(a["lat"], a["lon"], b["lat"], b["lon"])
                    if d <= CITY_MAX_KM:
                        add(members[x], members[y], min(CITY_TRANSFER_MAX, math.ceil(25 + 5 * d)))
        return paths

    # -- export --------------------------------------------------------------

    def build(self):
        self.join_border_trips()
        self.join_overlapping_trips()
        self.join_border_trips()  # un morceau recollé peut finir là où repart un autre (même numéro)
        self.report_suspect_cuts()
        routes = self.build_routes()

        # seules les gares desservies sont exportées
        used = [False] * len(self.stops)
        weight = [0.0] * len(self.stops)
        for r in routes:
            for t in r["trips"]:
                active = bin(t["days"]).count("1") / NDAYS
                for s, f in zip(r["stops"], r["flags"]):
                    used[s] = True
                    if not f & NO_PICKUP:
                        weight[s] += active
        remap = {}
        for i, u in enumerate(used):
            if u:
                remap[i] = len(remap)
        old = list(remap.keys())
        n = len(old)

        footpaths = self.build_footpaths(used)

        # villes
        city_keys = []
        city_index = {}
        stop_city = np.zeros(n, np.int32)
        for new, oi in enumerate(old):
            ck = self.stops[oi]["city_key"]
            if ck not in city_index:
                city_index[ck] = len(city_keys)
                city_keys.append(oi)
            stop_city[new] = city_index[ck]
        city_members = defaultdict(list)
        for new in range(n):
            city_members[stop_city[new]].append(new)

        def city_field(ci, f, fallback):
            v = self.stops[city_keys[ci]][f]
            return v if v not in (None, "") else fallback

        cities = []
        for ci in range(len(city_keys)):
            members = city_members[ci]
            s0 = self.stops[city_keys[ci]]
            lat = city_field(ci, "city_lat", None)
            lon = city_field(ci, "city_lon", None)
            if lat is None:
                pts = [(self.stops[old[m]]["lat"], self.stops[old[m]]["lon"]) for m in members if self.stops[old[m]]["lat"] is not None]
                lat = sum(p[0] for p in pts) / len(pts) if pts else 0.0
                lon = sum(p[1] for p in pts) / len(pts) if pts else 0.0
            ck = s0["city_key"]
            cities.append({
                # base des gares : id de la ville (Wikidata, "Q647") ; stations.csv : "TL" + id Trainline
                "id": ck[3:] if ck.startswith("tn:") else ("TL" + ck[4:]) if ck.startswith("ref:") else ck,
                "name": s0["city_name"], "country": s0["city_country"] or s0["country"],
                "lat": lat, "lon": lon,
            })

        # bitsets de jours dédoublonnés
        words = (NDAYS + 63) // 64
        day_sets, day_set_index = [], {}
        for t in self.trips.values():
            t["est"] = t.get("est", 0) & t["days"]
            for v in (t["days"], t["est"]):
                if v not in day_set_index:
                    day_set_index[v] = len(day_sets)
                    day_sets.append(v)
        day_bits = np.zeros(len(day_sets) * words, np.uint64)
        for i, v in enumerate(day_sets):
            for w in range(words):
                day_bits[i * words + w] = (v >> (64 * w)) & 0xFFFFFFFFFFFFFFFF

        # tableaux plats des routes
        route_stop_off = [0]
        route_trip_off = [0]
        route_time_off = [0]
        route_stops, route_flags, route_tz, route_checkin = [], [], [], []
        t_arr, t_dep, trip_days, trip_number, trip_type, trip_op, trip_est = [], [], [], [], [], [], []
        for r in routes:
            route_stops.extend(remap[s] for s in r["stops"])
            route_flags.extend(r["flags"])
            route_stop_off.append(len(route_stops))
            route_tz.append(r["tz"])
            route_checkin.append(r["checkin"])
            for t in r["trips"]:
                t_arr.extend(t["arr"])
                t_dep.extend(t["dep"])
                trip_days.append(day_set_index[t["days"]])
                trip_est.append(day_set_index[t["est"]])
                trip_number.append(t["number"])
                trip_type.append(t["type"])
                trip_op.append(t["op"])
            route_trip_off.append(len(trip_days))
            route_time_off.append(len(t_arr))
        if max(t_dep + t_arr) >= 65535:
            raise ValueError("horaire hors limite uint16")

        fp_off, fp_to, fp_min = [0], [], []
        for oi in old:
            for j, m in sorted(footpaths.get(oi, {}).items()):
                fp_to.append(remap[j])
                fp_min.append(m)
            fp_off.append(len(fp_to))

        change = []
        for oi in old:
            change.append(HUB_CHANGE if weight[oi] >= HUB_DAILY_DEPARTURES else MIN_CHANGE)

        self.stats.update({
            "stops": n, "cities": len(cities), "footpaths": len(fp_to), "stop_times": len(t_arr),
            "day_sets": len(day_sets),
        })
        meta = {
            "version": FORMAT_VERSION,
            "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "base_date": self.base_date.isoformat(),
            "ndays": NDAYS, "words": words,
            "timezones": self.timezones, "types": self.types,
            "operators": [{"id": o["id"].upper(), "name": o.get("name", o["id"])}
                          for o in self.operators + self.extra_operators],
            "stats": dict(self.stats),
        }

        w = BinWriter()
        w.add_json("meta", meta)
        w.add_strings("stop.id", [self.stops[o]["id"] for o in old])
        w.add_strings("stop.name", [self.stops[o]["name"] for o in old])
        w.add_strings("stop.country", [self.stops[o]["country"] for o in old])
        w.add("stop.lat", np.array([self.stops[o]["lat"] or 0.0 for o in old], np.float32))
        w.add("stop.lon", np.array([self.stops[o]["lon"] or 0.0 for o in old], np.float32))
        w.add("stop.tz", np.array([self.intern(self.timezones, self.stops[o]["tz"]) for o in old], np.uint8))
        w.add("stop.city", stop_city)
        w.add("stop.change", np.array(change, np.uint16))
        w.add("stop.weight", np.array([weight[o] for o in old], np.float32))
        w.add("stop.kind", np.array([self.stops[o].get("kind", 0) for o in old], np.uint8))
        meta["timezones"] = self.timezones  # stop.tz a pu en ajouter
        w.replace_json("meta", meta)

        w.add_strings("city.id", [c["id"] for c in cities])
        w.add_strings("city.name", [c["name"] for c in cities])
        w.add_strings("city.country", [c["country"] for c in cities])
        w.add("city.lat", np.array([c["lat"] for c in cities], np.float32))
        w.add("city.lon", np.array([c["lon"] for c in cities], np.float32))

        w.add("fp.off", np.array(fp_off, np.uint32))
        w.add("fp.to", np.array(fp_to, np.int32))
        w.add("fp.min", np.array(fp_min, np.uint16))

        w.add("route.stopoff", np.array(route_stop_off, np.uint32))
        w.add("route.stops", np.array(route_stops, np.int32))
        w.add("route.flags", np.array(route_flags, np.uint8))
        w.add("route.tripoff", np.array(route_trip_off, np.uint32))
        w.add("route.timeoff", np.array(route_time_off, np.uint32))
        w.add("route.tz", np.array(route_tz, np.uint8))
        w.add("route.checkin", np.array(route_checkin, np.uint16))

        w.add("time.arr", np.array(t_arr, np.uint16))
        w.add("time.dep", np.array(t_dep, np.uint16))

        w.add("trip.days", np.array(trip_days, np.uint32))
        w.add("trip.type", np.array(trip_type, np.uint16))
        w.add("trip.op", np.array(trip_op, np.uint8))
        # jours estimés de chaque trajet (index dans days.bits, comme trip.days) : voir PROLONGER_EXCLUS
        w.add("trip.est", np.array(trip_est, np.uint32))
        w.add_strings("trip.number", trip_number)
        w.add("days.bits", day_bits)
        return w


# ---------------------------------------------------------------------------
# Format binaire
#   en-tête : "TNNET001" | u32 nb_sections | u32 réservé
#   section : nom (24 o, UTF-8 complété par \0) | u8 type | 7 o réservés | u64 nb éléments | u64 nb octets
#             puis les données, complétées à un multiple de 8 octets. Tout est little-endian.
#   types   : 1=u8 2=u16 3=u32 4=i32 5=u64 6=f32
#   chaînes : deux sections "<nom>.off" (u32, n+1 offsets) et "<nom>.dat" (u8, UTF-8 concaténé)
# ---------------------------------------------------------------------------

DTYPES = {np.dtype("uint8"): 1, np.dtype("uint16"): 2, np.dtype("uint32"): 3,
          np.dtype("int32"): 4, np.dtype("uint64"): 5, np.dtype("float32"): 6}


class BinWriter:
    def __init__(self):
        self.sections = []

    def add(self, name, arr: np.ndarray):
        assert len(name) <= 24, name
        arr = np.ascontiguousarray(arr)
        self.sections.append((name, DTYPES[arr.dtype], arr.astype(arr.dtype.newbyteorder("<"), copy=False)))

    def add_json(self, name, obj):
        self.add(name, np.frombuffer(json.dumps(obj, ensure_ascii=False).encode("utf-8"), np.uint8))

    def replace_json(self, name, obj):
        self.sections = [s for s in self.sections if s[0] != name]
        self.add_json(name, obj)

    def add_strings(self, name, values):
        data = [v.encode("utf-8") for v in values]
        off = np.zeros(len(data) + 1, np.uint32)
        off[1:] = np.cumsum([len(d) for d in data]) if data else []
        self.add(name + ".off", off)
        self.add(name + ".dat", np.frombuffer(b"".join(data), np.uint8))

    def write(self, path):
        with open(path, "wb") as f:
            f.write(b"TNNET001")
            f.write(struct.pack("<II", len(self.sections), 0))
            for name, code, arr in self.sections:
                raw = arr.tobytes()
                f.write(name.encode("utf-8").ljust(24, b"\0"))
                f.write(struct.pack("<B7xQQ", code, arr.size, len(raw)))
                f.write(raw)
                f.write(b"\0" * (-len(raw) % 8))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--refresh", action="store_true", help="force le re-téléchargement des GTFS")
    parser.add_argument("--only", help="opérateurs à compiler, séparés par des virgules (ex. SNCF,SNCB)")
    parser.add_argument("--out", default=OUT_BIN, help="fichier produit (défaut : network.bin)")
    parser.add_argument("--inclure", help="opérateurs désactivés à compiler quand même, pour un essai en local "
                                          "(ex. DB,DB_REGIO) ; operators.json n'est pas modifié")
    args = parser.parse_args()

    with open(OPERATORS_FILE, encoding="utf-8") as f:
        extra = {x.strip().upper() for x in (args.inclure or "").split(",") if x.strip()}
        operators = [o for o in json.load(f) if (o.get("enabled", True) or o["id"].upper() in extra)
                     and (o.get("gtfs_url") or o.get("gtfs_path"))]
    if args.only:
        only = {x.strip().upper() for x in args.only.split(",")}
        operators = [o for o in operators if o["id"].upper() in only]

    ref = StationRef(STATIONS_CSV)
    builder = NetworkBuilder(operators, ref, Referentiel(REFERENTIEL_DIR))
    logging.info(f"📅 Fenêtre : {builder.day_dates[0]} → {builder.day_dates[-1]}")
    for op in operators:
        path = fetch_feed(op, args.refresh)
        if path:
            builder.load_feed(op, path)

    writer = builder.build()
    out_bin, out_gz = args.out, args.out + ".gz"
    writer.write(out_bin)
    with open(out_bin, "rb") as fi, gzip.open(out_gz, "wb", compresslevel=9) as fo:
        shutil.copyfileobj(fi, fo)
    if out_bin == OUT_BIN:
        with open(REPORT_PATH, "w", encoding="utf-8") as f:
            json.dump(dict(builder.stats), f, indent=2, ensure_ascii=False)

    if builder.dropped_stops:
        logging.warning(f"⚠️ {len(builder.dropped_stops)} arrêts sans position ni gare reconnue, retirés des trajets : "
                        f"{', '.join(sorted(builder.dropped_stops))}")
    logging.info(f"📊 {json.dumps(dict(builder.stats), ensure_ascii=False)}")
    logging.info(f"✅ {out_bin} : {os.path.getsize(out_bin) / 1e6:.2f} Mo | .gz : {os.path.getsize(out_gz) / 1e6:.2f} Mo")


if __name__ == "__main__":
    main()
