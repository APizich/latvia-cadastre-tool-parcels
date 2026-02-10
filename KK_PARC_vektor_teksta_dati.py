import streamlit as st
import requests
import shapefile
import tempfile
import os
import zipfile
import shutil
from io import BytesIO
import urllib3
import xml.etree.ElementTree as ET
import pandas as pd

# --- Configuration & SSL Setup ---
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
st.set_page_config(page_title="VZD Cadastre Merger", page_icon="🌍", layout="wide")

# --- Constants ---
DATASET_ID = "kadastra-informacijas-sistemas-atverti-telpiskie-dati"
TEXT_DATASET_ID = "kadastra-informacijas-sistemas-atvertie-dati"
CKAN_API_URL = f"https://data.gov.lv/dati/lv/api/3/action/package_show?id={DATASET_ID}"
TEXT_API_URL = f"https://data.gov.lv/dati/lv/api/3/action/package_show?id={TEXT_DATASET_ID}"

# --- Custom Styling ---
st.markdown("""
    <style>
    .stButton>button { width: 100%; border-radius: 5px; height: 3em; background-color: #007bff; color: white; font-weight: bold; }
    .stDataFrame { background-color: #ffffff; padding: 10px; border-radius: 10px; }
    </style>
    """, unsafe_allow_html=True)

# --- Helper Functions ---

@st.cache_data
def get_territory_list():
    headers = {'User-Agent': 'Mozilla/5.0'}
    try:
        response = requests.get(CKAN_API_URL, headers=headers, verify=False, timeout=10)
        data = response.json()
        resources = {}
        if data.get('success'):
            for res in data['result']['resources']:
                fmt = res.get('format', '').upper()
                url = res.get('url', '')
                name = res.get('name', '')
                if (fmt in ['SHP', 'ZIP'] or url.lower().endswith('.zip')) and name and url:
                    resources[name] = url
        return resources
    except: return {}

@st.cache_data
def get_text_resources():
    headers = {'User-Agent': 'Mozilla/5.0'}
    urls = {'land': None, 'address': None}
    try:
        r = requests.get(TEXT_API_URL, headers=headers, verify=False, timeout=10)
        data = r.json()
        if data.get('success'):
            for res in data['result']['resources']:
                name = res.get('name', '')
                if "3." in name and "Zemes vienību" in name: urls['land'] = res['url']
                if "7." in name and "adreses" in name: urls['address'] = res['url']
    except: pass
    return urls

def normalize_id(text):
    if text is None: return ""
    s = str(text).replace(" ", "").strip()
    return s.zfill(11) if s.isdigit() and len(s) < 11 else s

def format_lv_address(elem):
    parts = []
    street = (elem.findtext("Street") or "").strip()
    house = (elem.findtext("House") or "").strip()
    if street and house: parts.append(f"{street} {house}")
    elif street: parts.append(street)
    elif house: parts.append(house)
    village = (elem.findtext("Village") or "").strip()
    if village: parts.append(village)
    loc = []
    parish = (elem.findtext("Parish") or "").strip()
    town = (elem.findtext("Town") or "").strip()
    if parish: loc.append(parish)
    if town: loc.append(town)
    if loc: parts.append(", ".join(loc))
    county = (elem.findtext("County") or "").strip()
    if county: parts.append(county)
    p_idx = (elem.findtext("PostIndex") or "").strip()
    if p_idx:
        if p_idx.startswith("LV") and "-" not in p_idx: p_idx = p_idx.replace("LV", "LV-")
        parts.append(p_idx)
    return ", ".join(parts)

def parse_address_xml(xml_path):
    addr_map = {}
    try:
        context = ET.iterparse(xml_path, events=("end",))
        for event, elem in context:
            if elem.tag.endswith("AddressItemData"):
                rel = elem.find("ObjectRelation")
                if rel is not None:
                    cad_nr = rel.findtext("ObjectCadastreNr")
                    addr_data = elem.find("AddressData")
                    if cad_nr and addr_data is not None:
                        addr_map[normalize_id(cad_nr)] = format_lv_address(addr_data)
                elem.clear()
    except: pass
    return addr_map

def parse_land_xml(xml_path):
    data_map = {}
    try:
        context = ET.iterparse(xml_path, events=("end",))
        for event, elem in context:
            if elem.tag.endswith("ParcelItemData"):
                basic = elem.find("ParcelBasicData")
                if basic is not None:
                    cad_nr = basic.findtext("ParcelCadastreNr")
                    if cad_nr:
                        cid = normalize_id(cad_nr)
                        purposes = []
                        p_list = elem.find("LandPurposeList")
                        if p_list is not None:
                            for p_data in p_list.findall("LandPurposeData"):
                                kind = p_data.find("LandPurposeKind")
                                code = (kind.findtext("LandPurposeKindId") or "?").strip() if kind is not None else "?"
                                area = float(p_data.findtext("LandPurposeArea") or 0.0)
                                purposes.append((code, area))
                        purposes.sort(key=lambda x: (-x[1], x[0]))
                        data_map[cid] = {
                            'ATVK': (basic.findtext("ATVKCode") or "").strip(),
                            'PAR_AREA': float(basic.findtext("ParcelArea") or 0.0),
                            'PURL_MAX': purposes[0][0] if purposes else "",
                            'P_AREA_MAX': purposes[0][1] if purposes else 0.0,
                            'PURL_LST': ";".join([p[0] for p in purposes]),
                            'P_AREA_LST': ";".join([str(int(p[1])) for p in purposes]),
                            'LIZ_QUAL': float(basic.findtext("ParcelLizValue") or 0.0)
                        }
                elem.clear()
    except: pass
    return data_map

def merge_files(file_paths, out_path, land_map, addr_map, is_parcel=True):
    if not file_paths: return 0
    w = shapefile.Writer(out_path, encoding="utf-8")
    count = 0
    
    first_sf = None
    for path in file_paths:
        try:
            temp_sf = shapefile.Reader(path, encoding="utf-8")
            if len(temp_sf.fields) > 1: first_sf = temp_sf; break
        except: continue
    if not first_sf: return 0

    for field in first_sf.fields:
        if field[0] != 'DeletionFlag': w.field(*field)

    if is_parcel:
        fields = [("ATVK","C",10), ("ADDRESS","C",254), ("PAR_AREA","N",12,2), ("PURL_MAX","C",10), 
                  ("P_AREA_MAX","N",12,2), ("PURL_LST","C",254), ("P_AREA_LST","C",254), ("LIZ_QUAL","N",12,2)]
        for f in fields: w.field(*f)
    else: w.field("ADDRESS", "C", 254)

    kad_idx = -1
    f_names = [f[0].upper() for f in first_sf.fields]
    for i, name in enumerate(f_names):
        if name in ["CODE", "KAD_APZ", "PARCELCADASTRENR"]: kad_idx = i - 1; break

    for path in file_paths:
        try:
            with shapefile.Reader(path, encoding="utf-8") as sf:
                if len(sf.fields) != len(first_sf.fields): continue
                for sr in sf.iterShapeRecords():
                    cid = normalize_id(sr.record[kad_idx]) if kad_idx != -1 else ""
                    addr = addr_map.get(cid, "")
                    if is_parcel:
                        l = land_map.get(cid, {})
                        row = list(sr.record) + [l.get('ATVK', ""), addr, l.get('PAR_AREA'), l.get('PURL_MAX', ""), 
                                                 l.get('P_AREA_MAX', 0.0), l.get('PURL_LST', ""), l.get('P_AREA_LST', ""), l.get('LIZ_QUAL')]
                    else: row = list(sr.record) + [addr]
                    w.record(*row); w.shape(sr.shape)
                    count += 1
        except: continue
    w.close()
    
    p = file_paths[0].replace(".shp", ".prj")
    if os.path.exists(p): shutil.copy(p, out_path.replace(".shp", ".prj"))
    with open(out_path.replace(".shp", ".cpg"), "w") as cpg: cpg.write("UTF-8")
    return count

def process_territories(sel_names, res_map, sel_types, txt_urls, join_text):
    status = st.empty()
    headers = {'User-Agent': 'Mozilla/5.0'}
    counts = {"Parcels": 0, "Buildings": 0}
    
    with tempfile.TemporaryDirectory() as tmp:
        p_m, b_m = [], []
        for t in sel_names:
            status.text(f"Downloading Map: {t}")
            r = requests.get(res_map[t], headers=headers, verify=False, timeout=60)
            with zipfile.ZipFile(BytesIO(r.content)) as z:
                for f in z.namelist():
                    if any(x in f for x in ["KKParcel", "KKBuilding"]) and "Part" not in f and f.lower().endswith(".shp"):
                        for rf in [x for x in z.namelist() if x.startswith(f.rsplit('.', 1)[0])]: z.extract(rf, tmp)
                        if "KKParcel" in f: p_m.append(os.path.join(tmp, f))
                        else: b_m.append(os.path.join(tmp, f))
        l_map, a_map = {}, {}
        if join_text:
            for key, msg in [('address', 'Address (Dataset 7)'), ('land', 'Land (Dataset 3)')]:
                if txt_urls[key]:
                    r = requests.get(txt_urls[key], headers=headers, verify=False, stream=True)
                    with zipfile.ZipFile(BytesIO(r.content)) as z:
                        xmls = [f for f in z.namelist() if f.endswith('.xml')]
                        for i, x in enumerate(xmls):
                            status.text(f"Parsing {msg} XML: {len(xmls)-i} left")
                            z.extract(x, tmp)
                            if key == 'address': a_map.update(parse_address_xml(os.path.join(tmp, x)))
                            else: l_map.update(parse_land_xml(os.path.join(tmp, x)))
                            os.remove(os.path.join(tmp, x))

        zip_buf = BytesIO()
        with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            success = False
            if "KKParcel" in sel_types and p_m:
                status.text("Merging Parcels...")
                out = os.path.join(tmp, "Merged_Parcels.shp")
                c = merge_files(p_m, out, l_map, a_map, True)
                if c > 0:
                    for e in [".shp", ".shx", ".dbf", ".prj", ".cpg"]: zf.write(out.replace(".shp", e), f"Merged_Parcels{e}")
                    counts["Parcels"] = c
                    success = True
            if "KKBuilding" in sel_types and b_m:
                status.text("Merging Buildings...")
                out = os.path.join(tmp, "Merged_Buildings.shp")
                c = merge_files(b_m, out, {}, a_map, False)
                if c > 0:
                    for e in [".shp", ".shx", ".dbf", ".prj", ".cpg"]: zf.write(out.replace(".shp", e), f"Merged_Buildings{e}")
                    counts["Buildings"] = c
                    success = True
            
        if success:
            status.text("Finalizing ZIP Archive...")
            zip_buf.seek(0)
            return zip_buf.getvalue(), counts
    return None, counts

# --- Main App Interface ---

st.title("🌍 VZD Cadastre Merger")
st.markdown("Combines Spatial Polygons, Land Purpose Attributes, and Registered Addresses.")

with st.sidebar:
    st.header("⚙️ Configuration")
    join_text = st.toggle("Join XML Text Data", value=True)
    st.divider()
    with st.spinner("Checking VZD Open Data..."):
        res_map = get_territory_list()
        txt_urls = get_text_resources()
    if res_map: st.success(f"Connected to {len(res_map)} territories")

if res_map:
    t_names = sorted(list(res_map.keys()), key=lambda x: int(x.split('.')[0]) if x.split('.')[0].isdigit() else 999)
    
    c1, c2 = st.columns([2, 1])
    with c1:
        sel = st.multiselect("Select Territories:", t_names)
        if st.checkbox("Select All Territories"): sel = t_names
    with c2:
        types = st.multiselect("Layers:", ["KKParcel", "KKBuilding"], default=["KKParcel"])

    st.divider()

    if st.button("🚀 Process and Generate Data", type="primary"):
        if not sel: st.error("Please select territories")
        else:
            final_data, counts = process_territories(sel, res_map, types, txt_urls, join_text)
            if final_data:
                st.success("Data processed successfully!")
                
                # Show Summary Table
                summary_data = []
                for layer, count in counts.items():
                    if count > 0:
                        summary_data.append({"Layer": layer, "Total Polygons": count})
                
                if summary_data:
                    st.subheader("📊 Processing Summary")
                    st.table(pd.DataFrame(summary_data))

                st.download_button(
                    label="📥 Download Merged Shapefiles (.zip)",
                    data=final_data,
                    file_name="cadastre_merged_final.zip",
                    mime="application/zip"
                )

    with st.expander("ℹ️ Field Metadata (Parcels)"):
        st.markdown("""
        | Field | Origin | Description |
        | :--- | :--- | :--- |
        | **ATVK** | Dataset 3 | Administratīvi teritoriālās vienības kods |
        | **ADDRESS** | Dataset 7 | Adrese (standartpierakstā) |
        | **PURL_MAX** | Dataset 3 | Pēc platības lielākais NĪLM |
        | **P_AREA_MAX** | Dataset 3 | Platība lielākajam NĪLM (m2) |
        | **PURL_LST** | Dataset 3 | NĪLM saraksts |
        | **P_AREA_LST** | Dataset 3 | NĪLM platību saraksts (m2) |
        | **LIZ_QUAL** | Dataset 3 | LIZ kvalitatīvais novērtējums ballēs |
        """)