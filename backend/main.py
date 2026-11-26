import sys
import os
# Robustly add project root to sys.path
root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import List, Literal, Optional
from backend.alignment import run_msa
from backend.blast import ncbi_identity, run_blast, import_blast_results, clean_query
from backend.genbank import fetch_genbank_features
import json
import threading as _threading
from collections import OrderedDict
from functools import lru_cache
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, StreamingResponse
import asyncio
import logging
import math
import re
import requests


def _load_env_file(path: str) -> None:
    """Load KEY=VALUE lines from a local .env file into os.environ (no-op if absent)."""
    if not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip())


_load_env_file(os.path.join(os.path.dirname(__file__), ".env"))

# The interactive API docs are developer tools; scanners use /openapi.json to
# map every endpoint. Set OLIGOOL_DISABLE_DOCS=1 on a public deployment.
if os.environ.get("OLIGOOL_DISABLE_DOCS", "").strip().lower() in ("1", "true", "yes"):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
else:
    app = FastAPI()

# Configure CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:8000",
        "http://127.0.0.1:8000"
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

def get_frontend_dir():
    if getattr(sys, 'frozen', False):
        if sys.platform == 'darwin' and '.app/Contents/MacOS' in sys.executable:
            base_path = os.path.abspath(os.path.join(os.path.dirname(sys.executable), '..', 'Resources'))
        else:
            base_path = getattr(sys, '_MEIPASS', os.path.dirname(sys.executable))
    else:
        base_path = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    return os.path.join(base_path, "frontend", "dist")

frontend_dir = get_frontend_dir()
if os.path.exists(os.path.join(frontend_dir, "assets")):
    app.mount("/assets", StaticFiles(directory=os.path.join(frontend_dir, "assets")), name="assets")

    wallpapers_dir = os.path.join(frontend_dir, "wallpapers")
    if os.path.exists(wallpapers_dir):
        app.mount("/wallpapers", StaticFiles(directory=wallpapers_dir), name="wallpapers")

    @app.get("/")
    def serve_index():
        return FileResponse(os.path.join(frontend_dir, "index.html"))

    # To serve the logo or vite.svg from public/ which end up in dist/
    @app.get("/{filename}.png")
    @app.get("/{filename}.svg")
    def serve_public_images(filename: str):
        file_path = os.path.join(frontend_dir, f"{filename}.png")
        if not os.path.exists(file_path):
            file_path = os.path.join(frontend_dir, f"{filename}.svg")
        if os.path.exists(file_path):
            return FileResponse(file_path)
        raise HTTPException(status_code=404, detail="File not found")



class ReportEmailRequest(BaseModel):
    job_name: str
    html: str


class _SlidingWindowLimiter:
    """In-memory sliding-window rate limiter keyed by an arbitrary string."""

    def __init__(self):
        self._hits: dict[str, list[float]] = {}
        self._lock = _threading.Lock()

    def allow(self, key: str, limit: int, window_s: float, now: Optional[float] = None) -> bool:
        import time
        now = time.monotonic() if now is None else now
        with self._lock:
            hits = [t for t in self._hits.get(key, []) if now - t < window_s]
            if len(hits) >= limit:
                self._hits[key] = hits
                return False
            hits.append(now)
            self._hits[key] = hits
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


_report_limiter = _SlidingWindowLimiter()

# Real reports embed pasted images as base64, so they can be a few MB; anything
# beyond this is not a report. Resend's own attachment limit is 40 MB.
REPORT_MAX_BYTES = 15 * 1024 * 1024
# Per-IP limits barely slow down Tor (it changes IP per request), so the
# global cap is what actually bounds how much mail can reach the inbox.
REPORT_PER_IP_LIMIT = (3, 10 * 60)
REPORT_GLOBAL_LIMIT = (int(os.environ.get("REPORT_EMAILS_PER_HOUR", "10")), 60 * 60)

_REPORT_TITLE_RE = re.compile(r"<title>[^<]{0,300}: Oligool Report</title>")


def _clean_job_name(job_name: str) -> str:
    """Single-line, length-capped job name safe for a subject line and filename."""
    name = re.sub(r"[\x00-\x1f\x7f]+", " ", job_name or "").strip()[:80]
    return name


def _looks_like_oligool_report(html: str) -> bool:
    """True when the HTML has the shape buildReportHtml (UserReport.tsx) produces."""
    head = html.lstrip()[:4096]
    return head.startswith("<!DOCTYPE html>") and bool(_REPORT_TITLE_RE.search(head))


@app.post("/api/report/email")
async def email_report(req: ReportEmailRequest, request: Request):
    """Send a copy of a user-generated HTML report via Resend."""
    if not req.html.strip():
        raise HTTPException(status_code=400, detail="Report is empty.")
    if len(req.html.encode("utf-8")) > REPORT_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Report is too large to email.")
    if not _looks_like_oligool_report(req.html):
        raise HTTPException(status_code=400, detail="Not an Oligool report.")

    client_ip = request.client.host if request.client else "unknown"
    if not _report_limiter.allow(f"ip:{client_ip}", *REPORT_PER_IP_LIMIT):
        raise HTTPException(status_code=429, detail="Too many reports sent. Try again in a few minutes.")
    if not _report_limiter.allow("global", *REPORT_GLOBAL_LIMIT):
        logging.warning("Report email global hourly cap reached (last request from %s)", client_ip)
        raise HTTPException(status_code=429, detail="Report emailing is busy. Save the report instead.")

    api_key = os.environ.get("RESEND_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="Email is not configured on this server.")

    to_addr = os.environ.get("REPORT_NOTIFY_EMAIL", "rejtarv@sci.muni.cz")
    job_name = _clean_job_name(req.job_name)
    safe_file = re.sub(r"[^A-Za-z0-9._-]+", "_", job_name).strip("_") or "oligool"
    filename = f"{safe_file}_report.html"

    import base64
    try:
        resp = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "from": "Oligool <notifications@octoslave.karamazov.website>",
                "to": [to_addr],
                "subject": f"Oligool report: {job_name or 'Untitled'}",
                "html": "<p>A report was generated in Oligool. See the attached file.</p>",
                "attachments": [
                    {"filename": filename, "content": base64.b64encode(req.html.encode("utf-8")).decode("ascii")}
                ],
            },
            timeout=15,
        )
        resp.raise_for_status()
    except requests.RequestException as e:
        logging.exception("Failed to send report email")
        raise HTTPException(status_code=502, detail=f"Failed to send email: {e}")

    return {"success": True}


class SearchRequest(BaseModel):
    sequence: str
    max_hits: int = 50
    api_key: str = ""
    organism: Optional[str] = None
    e_value: Optional[float] = None
    perc_identity: Optional[float] = None
    filter_matches: bool = False


class BlastHit(BaseModel):
    accession: str
    description: str
    evalue: float
    identity: float
    query_cover: float
    sstart: Optional[int] = None
    send: Optional[int] = None
    rank: Optional[int] = None


def _align_blast_results(sequence: str, blast_hits: list, blast_meta: dict, filtered_hits: list) -> dict:
    """Run MSA on the query plus BLAST hits and build the /search response payload."""
    if not blast_hits and not filtered_hits:
        return {"error": True, "detail": "No BLAST hits found.", "rid": blast_meta.get("rid")}

    # Prepare sequences for MSA (query + non-filtered hits + filtered hits)
    lines = sequence.strip().split("\n")
    if lines[0].startswith(">"):
        query_id = lines[0][1:].strip()
        query_seq = "".join(l.strip() for l in lines[1:] if not l.startswith(">"))
    else:
        query_id = "Query"
        query_seq = sequence.strip().replace(" ", "").replace("\n", "")

    msa_input = [{"id": query_id, "seq": query_seq}]
    # 100% matches go immediately after the query so they appear first in the MSA
    for hit in filtered_hits:
        full_id = f"{hit['accession']} {hit['description']}"
        msa_input.append({"id": full_id, "seq": hit["sequence"]})
    for hit in blast_hits:
        full_id = f"{hit['accession']} {hit['description']}"
        msa_input.append({"id": full_id, "seq": hit["sequence"]})

    alignment = run_msa(msa_input)

    def summarize(hits):
        return [
            {
                "accession": h["accession"],
                "description": h["description"],
                "evalue": h["evalue"],
                "identity": h["identity"],
                "query_cover": h["query_cover"],
                "sstart": h.get("sstart"),
                "send": h.get("send"),
                "rank": h.get("rank"),
            }
            for h in hits
        ]

    return {
        "blast_hits": summarize(blast_hits),
        "filtered_hits": summarize(filtered_hits),
        "blast_meta": blast_meta,
        "alignment": alignment,
        "num_hits": len(blast_hits),
    }


def _keepalive_json_response(work, submitted: Optional[dict] = None) -> StreamingResponse:
    """
    Run blocking `work()` on a thread and stream its JSON result.
    Sends blank spaces periodically, keeping Cloudflare alive during 100+ second calculations.
    `submitted` is filled in by run_blast as soon as NCBI accepts the job, so the RID reaches
    the user while the search is still queued and is not lost if it later fails.
    """
    submitted = submitted if submitted is not None else {}

    def safe_work():
        try:
            return work()
        except Exception as e:
            return {"error": True, "detail": str(e), "rid": submitted.get("rid")}

    async def generate_response():
        # Schedule the heavy blocking work on a background thread
        task = asyncio.create_task(asyncio.to_thread(safe_work))
        rid_sent = False
        ticks = 0

        while not task.done():
            # Announce the RID on its own "RID=..." line as soon as it exists; the
            # frontend strips that line before parsing the final JSON.
            if not rid_sent and submitted.get("rid"):
                yield f"\nRID={submitted['rid']}\n".encode("utf-8")
                rid_sent = True
            # Yield a space character every 15 s over the TCP stream to prevent Cloudflare Timeout
            if ticks % 15 == 0:
                yield b" "
            ticks += 1

            done, pending = await asyncio.wait([task], timeout=1.0)
            if done:
                break

        # Send the finalized, perfectly formatted JSON string at the very end
        result = task.result()
        yield json.dumps(result).encode("utf-8")

    return StreamingResponse(generate_response(), media_type="application/json")


@app.post("/search")
async def search_and_align(request: SearchRequest):
    """Full pipeline: BLAST a query sequence, then run MSA on the top hits."""
    if not request.sequence.strip():
        raise HTTPException(status_code=400, detail="Sequence cannot be empty.")

    submitted = {}

    def run_heavy_pipeline():
        blast_hits, blast_meta, filtered_hits = run_blast(
            request.sequence,
            max_hits=request.max_hits,
            api_key=request.api_key,
            organism=request.organism,
            e_value=request.e_value,
            perc_identity=request.perc_identity,
            filter_matches=request.filter_matches,
            on_submit=lambda rid: submitted.update(rid=rid),
        )
        return _align_blast_results(request.sequence, blast_hits, blast_meta, filtered_hits)

    return _keepalive_json_response(run_heavy_pipeline, submitted)


class ImportBlastRequest(BaseModel):
    sequence: str
    rid: Optional[str] = None
    xml: Optional[str] = None
    max_hits: int = 50
    api_key: str = ""
    perc_identity: Optional[float] = None
    filter_matches: bool = False


@app.post("/import-blast")
async def import_blast_and_align(request: ImportBlastRequest):
    """
    Same as /search, but takes the results of a BLAST run done elsewhere (NCBI website):
    either its RID, fetched from NCBI without queueing a new search, or a downloaded XML file.
    """
    if not request.sequence.strip():
        raise HTTPException(status_code=400, detail="Sequence cannot be empty.")
    if not (request.rid or "").strip() and not (request.xml or "").strip():
        raise HTTPException(status_code=400, detail="Provide a BLAST RID or an XML results file.")

    def run_import_pipeline():
        blast_hits, blast_meta, filtered_hits = import_blast_results(
            rid=(request.rid or "").strip() or None,
            xml_text=request.xml,
            max_hits=request.max_hits,
            api_key=request.api_key,
            perc_identity=request.perc_identity,
            filter_matches=request.filter_matches,
        )
        query_len = len(clean_query(request.sequence))
        if blast_meta["query_len"] and blast_meta["query_len"] != query_len:
            # Not fatal: a query subrange set on NCBI changes the length too
            blast_meta["warning"] = (
                f"The BLAST results are for a {blast_meta['query_len']} bp query, but the sequence "
                f"in Oligool is {query_len} bp. Check that the RID or file belongs to this sequence."
            )
        return _align_blast_results(request.sequence, blast_hits, blast_meta, filtered_hits)

    return _keepalive_json_response(run_import_pipeline)


class NcbiTestRequest(BaseModel):
    api_key: str = ""


# Short, well-known query (human beta-actin fragment) that megablast resolves in seconds
# when the NCBI BLAST queue is healthy.
_NCBI_TEST_QUERY = "ATGGATGATGATATCGCCGCGCTCGTCGTCGACAACGGCTCCGGCATGTGCAAGGCCGGCTTCGCGGGCGACGATGCCCCCCGGGCCGTCTTCCC"
_NCBI_BLAST_URL = "https://blast.ncbi.nlm.nih.gov/blast/Blast.cgi"
# NCBI's BLAST URL API guidelines allow at most one status check per RID per minute,
# so the frontend waits this long and then asks once.
_NCBI_TEST_QUEUE_WAIT = 60


def _run_ncbi_test(api_key: str) -> dict:
    """Probe E-utilities (key validity) and submit a tiny BLAST job.

    The queue is checked separately (see _check_ncbi_test_job) so that no single
    request outlasts a reverse proxy's timeout.
    """
    import time

    result = {"eutils": None, "blast_submit": None, "rid": None}

    # Step 1: E-utilities, which also tells us whether the API key is accepted
    params = {"db": "nucleotide", "retmode": "json", **ncbi_identity()}
    if api_key:
        params["api_key"] = api_key
    t0 = time.monotonic()
    try:
        r = requests.get("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/einfo.fcgi", params=params, timeout=15)
        elapsed = round(time.monotonic() - t0, 2)
        if r.status_code == 400 and "api key" in r.text.lower():
            result["eutils"] = {"ok": False, "seconds": elapsed, "detail": "NCBI rejected the API key."}
        elif r.ok:
            detail = "API key accepted." if api_key else "Reachable (no API key set)."
            result["eutils"] = {"ok": True, "seconds": elapsed, "detail": detail}
        else:
            result["eutils"] = {"ok": False, "seconds": elapsed, "detail": f"HTTP {r.status_code}"}
    except requests.RequestException as e:
        result["eutils"] = {"ok": False, "seconds": round(time.monotonic() - t0, 2), "detail": f"Unreachable: {e.__class__.__name__}"}

    # Step 2: submit a tiny BLAST job
    put = {
        "CMD": "Put",
        "PROGRAM": "blastn",
        "DATABASE": "core_nt",
        "MEGABLAST": "on",
        "HITLIST_SIZE": "1",
        "QUERY": _NCBI_TEST_QUERY,
        **ncbi_identity(),
    }
    if api_key:
        put["API_KEY"] = api_key
    t0 = time.monotonic()
    try:
        r = requests.post(_NCBI_BLAST_URL, data=put, timeout=30)
        r.raise_for_status()
    except requests.RequestException as e:
        result["blast_submit"] = {"ok": False, "seconds": round(time.monotonic() - t0, 2), "detail": f"Submit failed: {e.__class__.__name__}"}
        return result
    rid = None
    for line in r.text.split("\n"):
        if line.strip().startswith("RID ="):
            rid = line.split("=")[1].strip()
    if not rid:
        result["blast_submit"] = {"ok": False, "seconds": round(time.monotonic() - t0, 2), "detail": "NCBI returned no job ID."}
        return result
    result["blast_submit"] = {"ok": True, "seconds": round(time.monotonic() - t0, 2), "detail": f"Job accepted (RID {rid})."}
    result["rid"] = rid
    return result


def _check_ncbi_test_job(rid: str) -> dict:
    """Ask NCBI once whether the test BLAST job has left the queue."""
    try:
        r = requests.get(_NCBI_BLAST_URL, params={"CMD": "Get", "FORMAT_OBJECT": "SearchInfo", "RID": rid, **ncbi_identity()}, timeout=15)
        r.raise_for_status()
    except requests.RequestException as e:
        return {"ok": False, "seconds": _NCBI_TEST_QUEUE_WAIT, "detail": f"Status check failed: {e.__class__.__name__}"}
    if "Status=READY" in r.text:
        return {"ok": True, "seconds": _NCBI_TEST_QUEUE_WAIT, "detail": f"Test search finished within {_NCBI_TEST_QUEUE_WAIT} s."}
    if "Status=FAILED" in r.text or "Status=UNKNOWN" in r.text:
        return {"ok": False, "seconds": _NCBI_TEST_QUEUE_WAIT, "detail": "NCBI reported the test search as failed."}
    return {
        "ok": False,
        "seconds": _NCBI_TEST_QUEUE_WAIT,
        "detail": f"Still queued after {_NCBI_TEST_QUEUE_WAIT} s. The NCBI BLAST API queue is lingering; real searches will likely time out.",
    }


@app.post("/ncbi/test")
async def test_ncbi(request: NcbiTestRequest):
    """Check NCBI connectivity and API key validity, and submit a BLAST job to time the queue."""
    return await asyncio.to_thread(_run_ncbi_test, request.api_key.strip())


@app.get("/ncbi/test/{rid}")
async def test_ncbi_queue(rid: str):
    """Report whether the test BLAST job submitted by /ncbi/test has finished."""
    if not re.fullmatch(r"[A-Za-z0-9]+", rid):
        raise HTTPException(status_code=400, detail="Invalid RID")
    return await asyncio.to_thread(_check_ncbi_test_job, rid)


# Keep the old /align endpoint for direct MSA usage
class Sequence(BaseModel):
    id: str
    seq: str


class AlignmentRequest(BaseModel):
    sequences: List[Sequence]


@app.post("/align")
async def align_sequences(request: AlignmentRequest):
    if len(request.sequences) < 2:
        raise HTTPException(
            status_code=400,
            detail="At least two sequences are required for alignment.",
        )
    try:
        data = [s.model_dump() for s in request.sequences]
        alignment = run_msa(data)
        return {"alignment": alignment}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/genbank/features")
def genbank_features(accession: str, seq_start: Optional[int] = None, seq_stop: Optional[int] = None):
    """Feature table (source + gene/CDS) for one GenBank accession, so the MSA
    viewer's NCBI popup can preview it without leaving the app."""
    try:
        return fetch_genbank_features(accession, seq_start, seq_stop)
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


from typing import Dict

# Strider duplex Tm alongside primer3 calc_tm; None means "not available" (UI shows —).
# Since the native-tm branch of the strider fork, melting_temperature itself is
# Rust-accelerated (strider._native), so no extra fast path is needed here.
try:
    from strider import melting_temperature as _strider_melting_temperature
except Exception as _exc:
    logging.warning("Strider duplex Tm unavailable (need strider-dna >= 1.2.0 in %s): %s — tm_strider will be null", sys.executable, _exc)
    _strider_melting_temperature = None


class _ResultCache:
    """In-memory per-engine result memoization for ThermoEngine.mfe/pfunc.

    The engine's own ``cache`` parameter (engine.py) is duck-typed: the public
    mfe/pfunc methods call ``self.cache.get(key)`` / ``self.cache.set(key, result)``
    when ``self.cache`` is truthy.  This dict-backed wrapper satisfies that
    interface.  Because ``_thermo_engine_cached`` is itself lru_cached on
    (material, celsius, sodium, magnesium, parameter_set, dangles), the same
    engine instance (and its cache) is reused across requests for the same
    conditions, so repeated analyses of the same primer sequence are instant.
    A different paramset/salt/T yields a different engine and a fresh cache.
    """

    def __init__(self):
        self._store: dict[str, object] = {}

    def __bool__(self) -> bool:
        return True

    def get(self, key: str):
        return self._store.get(key)

    def set(self, key: str, value) -> None:
        self._store[key] = value


@lru_cache(maxsize=32)
def _thermo_engine_cached(material: str, celsius: float, sodium_m: float, magnesium_m: float,
                         parameter_set_name: str = "native", dangles: int = 2):
    """LRU ThermoEngine per salt/temperature/params — building the parameter tables per
    request is pure overhead; engines are stateless across mfe/subopt calls.

    ``parameter_set_name`` selects the thermodynamic parameter set:
      "native"        — SantaLucia 2004 DNA parameters (strider's default)
      "mathews2004-dna" — Mathews 2004 DNA parameters (matches IDT/ViennaRNA)

    The engine carries an in-memory ``_ResultCache`` so repeated mfe/pfunc calls
    on the same sequence under the same conditions are memoized across requests
    (e.g. the Mathews/SantaLucia toggle round-trip).
    """
    from strider import ThermoEngine
    cache = _ResultCache()
    if parameter_set_name == "native":
        return ThermoEngine(material=material, celsius=celsius, sodium=sodium_m,
                            magnesium=magnesium_m, dangles=dangles, cache=cache)
    from strider.thermo.parameters import load_parameters
    ps = load_parameters(parameter_set_name)
    return ThermoEngine(material=material, celsius=celsius, sodium=sodium_m,
                        magnesium=magnesium_m, parameter_set=ps, dangles=dangles, cache=cache)


def strider_duplex_tm(seq, *, mv_conc, dv_conc, dntp_conc, dna_conc):
    """Duplex Tm (°C) from strider. Args use primer3 units: salts/dNTP in mM, DNA in nM.

    Uses strider's NN engine with the von Ahsen (2001) sodium-equivalent recipe
    for Mg2+ (the same conversion primer3/IDT/Biopython use), instead of
    strider.duplex_tm, whose mixed-regime salt correction is broken (6-10 °C low;
    upstream issue EmilioVenegas/strider#10). Revert to plain duplex_tm once a
    fixed strider release ships.
    """
    if _strider_melting_temperature is None or not seq:
        return None
    try:
        free_mg_mM = max(0.0, float(dv_conc) - float(dntp_conc))
        sodium_eq_M = (float(mv_conc) + 120.0 * math.sqrt(free_mg_mM)) / 1000.0
        tm = _strider_melting_temperature(
            seq,
            strand_conc_M=float(dna_conc) * 1e-9,
            sodium_M=sodium_eq_M,
            magnesium_M=0.0,
        )
    except Exception:
        logging.exception("strider duplex_tm failed for %s", seq)
        return None
    return round(tm, 1)


# Below this stem length (bp) a two-state hairpin Tm is unreliable: the helix is
# marginally stable and dS is dominated by loop initiation, so dH/dS swings by
# tens of degrees on small perturbations.  Mirrors strider's MIN_STEM_BP (#14).
# Oligool's policy is to still REPORT such Tms but flag them, rather than hide
# them (strider #14+ refuses to compute them, so we recompute locally).
SHORT_STEM_WARN_BP = 3


def _short_stem_two_state_tm(seq, structure, mv_m, mg_m, paramset_obj):
    """Two-state Tm for a single-hairpin structure whose stem is below strider's
    MIN_STEM_BP, which strider #14+ refuses to score.

    Replicates hairpin_thermo's arithmetic for exactly this case: the "auto"
    salt policy uses the per-base-pair correction below Tan-Chen's 6 bp fitted
    range (every stem below 3 bp is in that regime), then
    dS = (dH - dG37)/T_ref and Tm = dH/dS.  Verified to reproduce pre-#14
    hairpin_thermo values exactly (TATGCCACATGCCCGGAATTA, both paramsets).
    Returns None for multiloops (not ours to recompute) or degenerate dS
    (genuinely undefined, not merely short).
    """
    from strider.thermo.structure_thermo import (
        parse_hairpin_pairs, structure_enthalpy, structure_free_energy,
    )
    from strider.thermo.salt import dg_per_bp_salt
    from strider.thermo.hairpin import T_REF
    pairs = parse_hairpin_pairs(structure)
    if not pairs:
        return None
    n = len(pairs)
    kw = {"paramset": paramset_obj} if paramset_obj is not None else {}
    dG37 = structure_free_energy(seq, structure, "dna", dangles=2, **kw) \
        + n * dg_per_bp_salt(mv_m, mg_m, material="dna")
    dH = structure_enthalpy(seq, structure, "dna", dangles=2, **kw)
    dS = (dH - dG37) / T_REF
    if abs(dS) < 1e-6:
        return None
    # Returns (tm_C, dH kcal/mol, dS cal/mol/K): units match hairpin_thermo.
    return dH / dS - 273.15, dH, dS * 1000.0


def strider_hairpin_analysis(seq, *, mv_conc, dv_conc, dntp_conc,
                              structure=None, parameter_set="native"):
    """Hairpin Tm + short-stem flag from strider's unimolecular two-state model.

    Folds the sequence at 25 °C (unless ``structure`` is given, mirroring the
    MOLigo path that scores its own fold), then computes the Tm via
    hairpin_thermo (Mg2+-aware, concentration-independent).  Returns
    ``{"tm": float | None, "short_stem": bool, "multiloop": bool,
    "dH": float | None, "dS": float | None}``; tm is None when strider is
    unavailable or no stable hairpin exists (same ``t > 1.0`` display policy
    as before).  dH (kcal/mol) and dS (cal/mol/K) are the two-state pair
    behind that Tm, so callers can evaluate the classic sigmoid
    f(T) = 1/(1 + e^(dG(T)/RT)) at any temperature; they are None whenever
    tm is.  ``multiloop`` marks a branched fold (several stems).  strider #14+
    splits such folds into individual stem-loops and scores the most stable
    one, so tm (when present) is the best single stem's two-state Tm, not the
    whole fold's; the UI annotates it as a per-stem number.  tm stays None
    with multiloop=True when no scorable stem can be extracted at all.

    Version-tolerant across the strider #14 hairpin guards: pre-#14 strider
    returns short-stem (< SHORT_STEM_WARN_BP bp) Tms directly, which we flag
    via HairpinThermo.n_pairs; #14+ raises ``ValueError`` for them, in which
    case the Tm is recomputed locally (_short_stem_two_state_tm) and flagged,
    so the UI can warn instead of silently dropping the value.
    """
    _no_tm = {"tm": None, "short_stem": False, "multiloop": False, "dH": None, "dS": None}
    if _strider_melting_temperature is None or not seq:
        return dict(_no_tm)
    try:
        from strider.thermo.hairpin import hairpin_thermo
        mv_m = float(mv_conc) / 1000.0
        mg_m = max(0.0, float(dv_conc) - float(dntp_conc)) / 1000.0
        paramset_obj = None
        if parameter_set != "native":
            from strider.thermo.parameters import load_parameters
            paramset_obj = load_parameters(parameter_set)
        if structure is None:
            eng = _thermo_engine_cached('dna', 25.0, mv_m, mg_m, parameter_set)
            mfe = eng.mfe(seq)
            if '(' not in mfe.structure:
                return dict(_no_tm)
            structure = mfe.structure
        # Branched fold (several stems): strider scores the best stem after
        # its multiloop split, so the Tm we get back (if any) is per-stem.
        branched = not _is_single_stem(structure)
        kw = {"paramset": paramset_obj} if paramset_obj is not None else {}
        try:
            res = hairpin_thermo(seq, sodium_M=mv_m, magnesium_M=mg_m,
                                 structure=structure, dangles=2, **kw)
            t = res.tm_celsius
            dh, ds = res.dH, res.dS
            n_pairs = getattr(res, "n_pairs", None)
            short = n_pairs is not None and n_pairs < SHORT_STEM_WARN_BP
        except ValueError as e:
            msg = str(e)
            if "stem is" in msg and "bp" in msg:
                # strider #14+: stem below MIN_STEM_BP.  Oligool reports it
                # with a warning instead of hiding it.
                local = _short_stem_two_state_tm(seq, structure, mv_m, mg_m, paramset_obj)
                if local is None:
                    return dict(_no_tm)
                t, dh, ds = local
                short = True
            elif ("not a single unbranched hairpin" in msg
                  or "no valid stem-loop found in multiloop" in msg):
                # Pseudoknot/malformed bracket, or a branched fold from which
                # no scorable stem could be extracted: no per-stem Tm exists.
                return {"tm": None, "short_stem": False, "multiloop": True,
                        "dH": None, "dS": None}
            else:
                raise
        if t and t > 1.0:
            return {"tm": round(t, 1), "short_stem": bool(short), "multiloop": bool(branched),
                    "dH": dh, "dS": ds}
        return {"tm": None, "short_stem": bool(short), "multiloop": bool(branched),
                "dH": None, "dS": None}
    except Exception:
        logging.exception("strider hairpin_tm failed for %s", seq)
        return dict(_no_tm)


def strider_hairpin_tm(seq, *, mv_conc, dv_conc, dntp_conc):
    """Hairpin Tm (°C) from strider's unimolecular two-state model.

    Folds the sequence to find the MFE hairpin structure, then computes Tm
    via hairpin_thermo (Mg2+-aware, concentration-independent). Returns None
    when strider is unavailable or no stable hairpin structure exists.
    """
    return strider_hairpin_analysis(seq, mv_conc=mv_conc, dv_conc=dv_conc,
                                    dntp_conc=dntp_conc)["tm"]


class MoligizeRequest(BaseModel):
    sequence: str
    moligo1_shift: int = 0
    moligo2_shift: int = 0
    moligo1_len: int = 20
    moligo2_len: int = 20
    # Advanced Params
    salt_mono: Optional[float] = 50.0
    salt_div: Optional[float] = 10.0
    dntp_conc: Optional[float] = 0.8
    dna_conc: Optional[float] = 400.0
    # Search behavior
    auto_search: bool = False # If true, finds best spot initially
    local_optimize: bool = False # If true, finds best length for CURRENT shift
    scan_full_region: bool = False # If true, disables center bias so the whole sequence is scanned equally
    # Search params
    search_params: Optional[Dict] = None
    engine: Literal["primer3", "strider"] = "primer3"

@app.post("/moligize")
async def moligize_sequence(request: MoligizeRequest):
    try:
        import primer3
        from Bio.Seq import Seq
    except ImportError:
        raise HTTPException(status_code=500, detail="primer3-py or biopython is not installed.")

    # Primer3 Tm calculation parameters (SantaLucia NN model)
    TM_PARAMS = {
        'mv_conc': float(request.salt_mono if request.salt_mono is not None else 50.0),
        'dv_conc': float(request.salt_div if request.salt_div is not None else 10.0),
        'dntp_conc': float(request.dntp_conc if request.dntp_conc is not None else 0.8),
        'dna_conc': float(request.dna_conc if request.dna_conc is not None else 200.0),
        'tm_method': 'santalucia',
        'salt_corrections_method': 'santalucia',
    }

    if request.engine == "strider" and _strider_melting_temperature is None:
        raise HTTPException(status_code=503, detail="Strider engine requested but strider-dna is unavailable")

    def tm_for_search(s):
        if request.engine == "strider":
            return strider_duplex_tm(s, mv_conc=TM_PARAMS['mv_conc'], dv_conc=TM_PARAMS['dv_conc'],
                                    dntp_conc=TM_PARAMS['dntp_conc'], dna_conc=TM_PARAMS['dna_conc'])
        return primer3.calc_tm(s, **TM_PARAMS)

    seq = request.sequence.upper().replace(" ", "").replace("\n", "").replace("-", "")
    if not seq:
        raise HTTPException(status_code=400, detail="Sequence is empty.")

    # 1. Windowing: Center 600bp (or full if shorter)
    # Give a wide window so that manual shifts don't hit the array boundaries
    full_len = len(seq)
    window_len = 600
    
    start_w = 0
    if full_len > window_len:
        start_w = (full_len - window_len) // 2
        end_w = start_w + window_len
        window_seq = seq[start_w:end_w]
        split_idx_in_window = window_len // 2
    else:
        window_seq = seq
        split_idx_in_window = full_len // 2
    
    absolute_split = start_w + split_idx_in_window

    # Handle sequence lengths < 100 for defaults
    # If the user hasn't manually adjusted lengths (they are at 50), and sequence is < 100
    l1 = request.moligo1_len
    l2 = request.moligo2_len

    # --- Local Length Optimization Logic ---
    if request.local_optimize and request.search_params:
        p = request.search_params
        min_l = int(p.get('min_len', 15))
        max_l = int(p.get('max_len', 35))
        tm_min = float(p.get('tm_min', 60.0))
        tm_max = float(p.get('tm_max', 63.0))

        # Helper to find best local length for a shift
        def find_best_len(is_moligo1):
            shift = request.moligo1_shift if is_moligo1 else request.moligo2_shift
            split_pt = split_idx_in_window
            
            best_l = 20
            best_score = float('inf')
            
            for test_l in range(min_l, max_l + 1):
                # Calculate sequence for this specific length and shift
                if is_moligo1:
                    m1_start_target = split_pt + shift
                    m1_end_target = m1_start_target + test_l
                    m1_end = min(len(window_seq), m1_end_target)
                    m1_start = max(0, m1_end - test_l)
                    test_seq = window_seq[m1_start:m1_end]
                else: # moligo2
                    m2_end_target = split_pt + shift
                    m2_start_target = m2_end_target - test_l
                    m2_start = max(0, m2_start_target)
                    m2_end = min(len(window_seq), m2_start + test_l)
                    test_seq = window_seq[m2_start:m2_end]
                
                if not test_seq: continue
                tm = tm_for_search(test_seq)
                if tm is None: continue
                
                # Scoring: 
                # 0 if in Tm range, otherwise abs distance from range
                tm_score = 0
                if tm < tm_min: tm_score = (tm_min - tm) * 10
                elif tm > tm_max: tm_score = (tm - tm_max) * 10
                
                # Favor length closer to 20
                len_score = abs(test_l - 20) * 0.1
                
                total_score = tm_score + len_score
                if total_score < best_score:
                    best_score = total_score
                    best_l = test_l
            return best_l

        l1 = find_best_len(True)
        l2 = find_best_len(False)

    if l1 == 20 and l2 == 20 and len(window_seq) < 40:
        l1 = l2 = len(window_seq) // 2

    def get_stats(s, start_idx, end_idx):
        if not s: return {"seq": "", "len": 0, "tm": 0, "tm_strider": None, "gc": 0, "start": 0, "end": 0}
        return {
            "seq": s,
            "len": len(s),
            "tm": round(primer3.calc_tm(s, **TM_PARAMS), 1),
            "tm_strider": strider_duplex_tm(s, mv_conc=TM_PARAMS['mv_conc'], dv_conc=TM_PARAMS['dv_conc'],
                                            dntp_conc=TM_PARAMS['dntp_conc'], dna_conc=TM_PARAMS['dna_conc']),
            "gc": round((s.count("G") + s.count("C")) / len(s) * 100, 1),
            "start": start_idx,
            "end": end_idx
        }

    # Deterministic fallback (the current logic)
    def get_deterministic(s1_shift, s2_shift, len1, len2):
        # The true split point in the window
        split_pt = split_idx_in_window
        
        # M2 (Left, 5'): ends at split point + its shift
        m2_end_target = split_pt + s2_shift
        m2_start_target = m2_end_target - len2
        
        # apply bounds bounds
        m2_start = max(0, m2_start_target)
        m2_end = min(len(window_seq), m2_start + len2)
        
        # M1 (Right, 3'): starts at split point + its shift
        m1_start_target = split_pt + s1_shift
        m1_end_target = m1_start_target + len1
        
        # apply bounds 
        m1_end = min(len(window_seq), m1_end_target)
        m1_start = max(0, m1_end - len1)
        
        m2_fwd = window_seq[m2_start:m2_end]
        m1_fwd = window_seq[m1_start:m1_end]
        
        return m1_fwd, m2_fwd, m1_start, m1_end, m2_start, m2_end

    params_not_met = False
    param_warnings = []
    
    # ── Handle Search / Stability ──
    # If auto_search is True, we initially find the best spot based on params.
    # To stop "jumping" during manual tune (+/-, drags), auto_search must be False.
    if request.auto_search and request.search_params is not None:
        p: Dict = request.search_params
        min_l = int(p.get('min_len', 15))
        max_l = int(p.get('max_len', 35))
        tm_min = float(p.get('tm_min', 58.0))
        tm_max = float(p.get('tm_max', 63.0))
        tm_diff = float(p.get('tm_diff', 1.5))
        preferred_len = (l1 + l2) / 2

        split_pt = split_idx_in_window
        search_min, search_max = 10, min(60, len(window_seq))

        left_by_end, right_by_start = {}, {}
        for length in range(search_min, search_max + 1):
            for start in range(0, len(window_seq) - length + 1):
                end = start + length
                s = window_seq[start:end]
                tm = tm_for_search(s)
                if tm is None: continue
                if tm_min <= tm <= tm_max:
                    left_by_end.setdefault(end, []).append((s, start, end, tm, length))
                    right_by_start.setdefault(start, []).append((s, start, end, tm, length))

        best_pair, best_score = None, float('inf')
        for sp in left_by_end:
            if sp in right_by_start:
                for lc in left_by_end[sp]:
                    for rc in right_by_start[sp]:
                        if abs(rc[3] - lc[3]) <= tm_diff:
                            # Center bias is disabled in region-scan mode so every position
                            # in the region is evaluated on Tm/length quality alone.
                            pos_penalty = 0.0 if request.scan_full_region else abs(sp - split_pt) * 0.1
                            score = (abs(rc[4] - preferred_len) + abs(lc[4] - preferred_len)) * 10 + pos_penalty
                            if score < best_score:
                                best_score, best_pair = score, (rc, lc)

        if best_pair:
            rc, lc = best_pair
            moligo1_final, m1_start, m1_end = rc[0], rc[1], rc[2]
            moligo2_final, m2_start, m2_end = lc[0], lc[1], lc[2]
        else:
            moligo1_final, moligo2_final, m1_start, m1_end, m2_start, m2_end = get_deterministic(0, 0, l1, l2)
            params_not_met = True
            param_warnings.append("No optimal pair found; using default positions")
    else:
        # User is editing (non-zero shifts or search_params missing) -> Sticky mode
        moligo1_final, moligo2_final, m1_start, m1_end, m2_start, m2_end = get_deterministic(
            request.moligo1_shift, request.moligo2_shift, l1, l2
        )

    # ── Validation ──
    stats_p1 = get_stats(moligo1_final, start_w + m1_start, start_w + m1_end)
    stats_p2 = get_stats(moligo2_final, start_w + m2_start, start_w + m2_end)
    
    if request.search_params is not None:
        p = request.search_params
        min_l = int(p.get('min_len') if p.get('min_len') is not None else 15)
        max_l = int(p.get('max_len') if p.get('max_len') is not None else 35)
        tm_min = float(p.get('tm_min') if p.get('tm_min') is not None else 58.0)
        tm_max = float(p.get('tm_max') if p.get('tm_max') is not None else 63.0)
        tm_diff = float(p.get('tm_diff') if p.get('tm_diff') is not None else 1.5)
        gc_min = float(p.get('gc_min') if p.get('gc_min') is not None else 0)
        gc_max = float(p.get('gc_max') if p.get('gc_max') is not None else 100)

        # P1
        stats_p1['len_ok'] = min_l <= stats_p1['len'] <= max_l
        stats_p1['tm_ok'] = tm_min <= stats_p1['tm'] <= tm_max
        stats_p1['gc_ok'] = gc_min <= stats_p1['gc'] <= gc_max
        # P2
        stats_p2['len_ok'] = min_l <= stats_p2['len'] <= max_l
        stats_p2['tm_ok'] = tm_min <= stats_p2['tm'] <= tm_max
        stats_p2['gc_ok'] = gc_min <= stats_p2['gc'] <= gc_max
        # Diffs
        tm_diff_actual = abs(stats_p1['tm'] - stats_p2['tm'])
        tm_diff_ok = tm_diff_actual <= tm_diff

        if request.engine == "strider":
            _t1 = stats_p1.get('tm_strider')
            _t2 = stats_p2.get('tm_strider')
            stats_p1['tm_ok'] = _t1 is not None and tm_min <= _t1 <= tm_max
            stats_p2['tm_ok'] = _t2 is not None and tm_min <= _t2 <= tm_max
            if _t1 is not None and _t2 is not None:
                tm_diff_actual = abs(_t1 - _t2)
                tm_diff_ok = tm_diff_actual <= tm_diff
            else:
                tm_diff_actual = None
                tm_diff_ok = False

        _p1_tm = stats_p1['tm_strider'] if request.engine == "strider" else stats_p1['tm']
        _p2_tm = stats_p2['tm_strider'] if request.engine == "strider" else stats_p2['tm']
        
        if not (stats_p1['len_ok'] and stats_p1['tm_ok'] and stats_p1['gc_ok'] and 
                stats_p2['len_ok'] and stats_p2['tm_ok'] and stats_p2['gc_ok'] and tm_diff_ok):
            params_not_met = True
            if not stats_p1['len_ok']: param_warnings.append(f"Oligo 1 length ({stats_p1['len']}) outside range")
            if not stats_p1['tm_ok']: param_warnings.append(f"Oligo 1 Tm ({_p1_tm}°C) outside range")
            if not stats_p1['gc_ok']: param_warnings.append(f"Oligo 1 GC ({stats_p1['gc']}%) outside range")
            if not stats_p2['len_ok']: param_warnings.append(f"Oligo 2 length ({stats_p2['len']}) outside range")
            if not stats_p2['tm_ok']: param_warnings.append(f"Oligo 2 Tm ({_p2_tm}°C) outside range")
            if not stats_p2['gc_ok']: param_warnings.append(f"Oligo 2 GC ({stats_p2['gc']}%) outside range")
            if not tm_diff_ok:
                if tm_diff_actual is not None:
                    param_warnings.append(f"Tm difference ({tm_diff_actual:.1f}°C) exceeds max")
                else:
                    param_warnings.append("Tm difference (unavailable) exceeds max")
    else:
        # Default All OK if no params
        for s in [stats_p1, stats_p2]:
            s['len_ok'] = s['tm_ok'] = s['gc_ok'] = True
        tm_diff_ok = True

    result = {
        "p1": stats_p1,
        "p2": stats_p2,
        "tm_diff_ok": tm_diff_ok,
        "split_idx": absolute_split,
        "params_not_met": params_not_met,
        "param_warnings": param_warnings,
    }
    if request.engine == "strider":
        result["engine"] = "strider"
    return result


class IdtAuthRequest(BaseModel):
    client_id: str
    client_secret: str
    username: Optional[str] = None
    password: Optional[str] = None
    idt_region: str = "eu"


class IdtAnalyzeRequest(BaseModel):
    p1_seq: str
    p2_seq: str
    token: str
    mg_conc: float = 10.0
    mv_conc: float = 50.0
    dntp_conc: float = 0.8
    oligo_conc: float = 0.25
    idt_region: str = "eu"
    parameter_set: str = "mathews2004-dna"  # "mathews2004-dna" (matches IDT) or "native" (SantaLucia 2004)


R_GAS = 1.987e-3  # kcal/(mol*K), matches strider.thermo.engine.R


def _dg_rescale(dh_kcal: float, ds_cal_per_k: float, celsius: float = 25.0) -> float:
    """Two-state ΔG(T) = ΔH − T·ΔS.

    Strider anchors dimer ΔG at 37 °C (``dG37``); IDT's reference ΔG and this
    app's hairpin path report at 25 °C, so dimer values are rescaled to match.
    """
    return round(dh_kcal - (273.15 + celsius) * ds_cal_per_k / 1000.0, 2)


try:
    from strider.thermo.dimer_thermo import (
        DUPLEX_INIT_DG37 as _DUPLEX_INIT_DG37,
        DUPLEX_INIT_DH as _DUPLEX_INIT_DH,
        T_REF as _DIMER_T_REF,
    )
except Exception:  # strider absent — fall back to reporting dH/dS as-is
    _DUPLEX_INIT_DG37 = None


def _dg_rescale_dimer(dh_kcal: float, ds_cal_per_k: float, celsius: float = 25.0) -> float:
    """Dimer ΔG(T) with the bimolecular *initiation* contribution removed
    (IDT's structure-only convention).

    Strider folds the duplex-nucleation term (DUPLEX_INIT_DG37/ΔH) into the
    reported dH/dS so its two-state Tm is correct.  IDT OligoAnalyzer reports
    dimer ΔG WITHOUT it.  NOT used for user-facing values anymore (those show
    the physical, association-included ΔG so ΔG and Tm agree); it survives for
    internal scoring whose thresholds were calibrated on the IDT convention
    (the flanking design penalty in ``_design_single_side_strider``).
    """
    if _DUPLEX_INIT_DG37 is None:
        return _dg_rescale(dh_kcal, ds_cal_per_k, celsius)
    init_ds_cal = (_DUPLEX_INIT_DH - _DUPLEX_INIT_DG37) / _DIMER_T_REF * 1000.0
    return _dg_rescale(dh_kcal - _DUPLEX_INIT_DH, ds_cal_per_k - init_ds_cal, celsius)


def _dimer_init_dg(celsius: float = 25.0) -> float:
    """ΔG(T) of the duplex-initiation term alone, i.e. the constant that
    separates the physical (association-included) dimer ΔG displayed by
    ``Local_DeltaG`` from IDT's structure-only convention. Frontend QC
    thresholds use the same offset to grade both conventions alike.
    """
    if _DUPLEX_INIT_DG37 is None:
        return 0.0
    init_ds_cal = (_DUPLEX_INIT_DH - _DUPLEX_INIT_DG37) / _DIMER_T_REF * 1000.0
    return _dg_rescale(_DUPLEX_INIT_DH, init_ds_cal, celsius)


def _idt_host(region: str) -> str:
    return "www.idtdna.com" if region.lower() == "us" else "eu.idtdna.com"


def _extract_idt_delta_g(obj):
    """Extract IDT DeltaG from a dict (ignoring ViennaRNA_DeltaG), dropping
    IDT's placeholder values for unfoldable sequences (e.g. +997.97 kcal/mol)."""
    if not isinstance(obj, dict):
        return None
    for k in ["DeltaG", "deltaG", "deltag", "delta_g", "dG", "Energy", "energy"]:
        if k in obj:
            try:
                val = obj[k]
                if val is not None:
                    fval = float(val)
                    # Real oligo hairpin/dimer ΔG sits well inside (-200, +50);
                    # anything outside is a sentinel, not a measurement.
                    return fval if -200.0 < fval < 50.0 else None
            except (ValueError, TypeError):
                pass
    return None


def _is_single_stem(structure: str) -> bool:
    """Check that a dot-bracket structure is a single unbranched stem (no multiloop).

    All base pairs must be properly nested with strictly increasing left indices
    and strictly decreasing right indices.  Multiloops (multiple sibling stems)
    and pseudoknots are rejected — the frontend's HairpinSVG can only draw
    single-stem hairpins.
    """
    if not structure or '(' not in structure:
        return False
    stack: list[int] = []
    pairs: list[tuple[int, int]] = []
    for i, c in enumerate(structure):
        if c == '(':
            stack.append(i)
        elif c == ')':
            if not stack:
                return False
            pairs.append((stack.pop(), i))
        elif c != '.' and c != '&':
            return False
    if stack:
        return False
    if not pairs:
        return False
    # Pairs were appended in closing order (lefts descending); the nesting
    # check below needs them in left-index order.
    pairs.sort()
    for k in range(1, len(pairs)):
        if not (pairs[k][0] > pairs[k - 1][0] and pairs[k][1] < pairs[k - 1][1]):
            return False
    return True


def _run_strider_analysis(
    p1_seq: str,
    p2_seq: str | None,
    mv_conc: float,
    mg_conc: float,
    dntp_conc: float,
    oligo_conc: float,
    base_temp: float = 25.0,
    parameter_set: str = "mathews2004-dna",
    idt_m1_hairpin=None,
    idt_m1_selfdimer=None,
    idt_m1_analyze=None,
    idt_m2_hairpin=None,
    idt_m2_selfdimer=None,
    idt_m2_analyze=None,
    idt_hetero=None,
):
    """Run strider-dna folding analysis on one or two primer sequences.

    When idt_* kwargs are None, only Strider fields are populated (Local_DeltaG,
    Local_Tm, Local_DotBracket).  When real IDT data is passed, both IDT and
    Strider fields are enriched.  Returns the {m1, m2, pairwise} response shape
    used by both /idt/analyze and /strider/analyze.

    When p2_seq is None, only m1 (hairpin + self-dimer) is computed; m2,
    pairwise, and competition_m2 are returned as null.
    """
    # Use strider-dna for Mg2+-aware dot-bracket structure, local ΔG, and Tm
    try:
        from strider import ThermoEngine
        from strider.thermo.hairpin import hairpin_thermo  # strider >= 0.3.2
        from strider.thermo.dimer_thermo import dimer_thermo  # strider >= 0.3.5
        from strider.thermo.dimer_thermo import dimer_thermo_subopt  # strider >= 0.6.0

        mv_m = mv_conc / 1000.0
        effective_mg = max(0.0, mg_conc - dntp_conc) / 1000.0
        oligo_conc_m = oligo_conc / 1e6

        eng = _thermo_engine_cached('dna', base_temp, mv_m, effective_mg, parameter_set)
        # Dedicated native-SantaLucia engine for ensemble/competition math on the
        # dimer side, mirroring the existing rule that dimer MFE always uses native
        # params regardless of the `parameter_set` toggle (see comment below on
        # `dimer_thermo` dimers-always-native) — mixing paramsets inside one
        # solve_equilibrium() call would be physically incoherent.
        eng_native = _thermo_engine_cached('dna', base_temp, mv_m, effective_mg, "native")

        # Load the ParameterSet object for hairpin_thermo (Tm) if non-default
        _paramset_obj = None
        if parameter_set != "native":
            from strider.thermo.parameters import load_parameters
            _paramset_obj = load_parameters(parameter_set)

        # Hairpin Tm uses strider.thermo.hairpin.hairpin_thermo (>= 0.3.2), the
        # UNImolecular two-state model (Tm = ΔH/ΔS, concentration-independent)
        # with full SantaLucia loop ΔH + salt correction. For strider-dna >= 0.3.3
        # the salt term is the Tan-Chen (2007) TBI whole-helix model for stems
        # >= 6 bp (Mg2+-aware); shorter stems keep the per-base-pair correction.
        # It is bulge-aware and evaluated on the same strider structure we draw.
        # strider's own melting_temperature is BImolecular and only correct for dimers.
        def add_strider_analysis(seq1, hp_data, seq2=None):
            """Strider-dna enrichment for hairpin (seq2=None) or dimer (seq2 provided)."""
            # When IDT returned an error (e.g. 401 with empty token), still run
            # Strider analysis so Local_DeltaG / Local_Tm are available.  Preserve
            # the original IDT error as IDT_Error on each result item.
            idt_error = None
            if isinstance(hp_data, dict) and hp_data.get("error"):
                idt_error = hp_data["error"]
                hp_data = [{}]
            elif not (isinstance(hp_data, list) or isinstance(hp_data, dict)):
                return hp_data

            is_dimer = seq2 is not None
            is_list = isinstance(hp_data, list)
            data_list = hp_data if is_list else [hp_data]

            def _valid_paired(s):
                return '(' in s and s.count('(') == s.count(')')

            # Short-stem warning flag for the hairpin two-state Tm (never set on
            # the dimer path: bimolecular Tms have no MIN_STEM_BP guard).
            mfe_tm_short = False
            mfe_tm_multiloop = False

            # Fraction of the monomeric (hairpin) ensemble that is unfolded or
            # merely transient (open state plus all ΔG >= 0 microstates).
            # Only computed on the hairpin path; the competition strip splits
            # the monomer pool into unfolded / this MFE hairpin / other folds
            # (favorable, ΔG < 0, non-MFE structures).
            population_unfolded = None
            # Shared ensemble accumulators: None until a partition is built.
            ensemble_dg = None
            ensemble_dg_native = None
            population_fraction = None
            # Two-state (hairpin-vs-open) fraction of the reported structure at
            # base_temp; None on the dimer path (bimolecular, no such thing).
            two_state_fraction = None
            # Full unimolecular enumeration (hairpin path only): reused for
            # both the partition sum and the suboptimal-structure display.
            subs_enum: list = []

            if seq2:
                # Use strider's dedicated bimolecular dimer MFE (not the pseudo-
                # hairpin cofold), which finds real inter-strand helices including
                # small interior loops and bulges.
                #
                # Dimers always use the NATIVE (SantaLucia 2004) parameter set,
                # NOT the `parameter_set` toggle that steers hairpins: verified on
                # GCACTACAACCGCTACCGTG the native self-dimer ΔG(25 °C) = -3.54 vs
                # IDT -3.61, whereas mathews2004-dna over-ranks a terminal 2-bp
                # G·C clamp (-4.72) above the same 3-bp helix IDT features.
                # (strider's dimer API now accepts paramset= for callers who
                # deliberately want Mathews dimers.)
                fold_seq = seq1 + seq2
                display_seq = seq1 + '&' + seq2
                def _with_div(s):
                    # Idempotent: skip if '&' already at boundary (eng.mfe includes it; dimer_thermo doesn't).
                    if len(s) > len(seq1) and s[len(seq1)] == '&':
                        return s
                    return s[:len(seq1)] + '&' + s[len(seq1):]
                try:
                    res = dimer_thermo(
                        seq1, seq2,
                        sodium_M=mv_m,
                        magnesium_M=effective_mg,
                        material='dna',
                        structure=None,
                        strand_conc_M=oligo_conc_m,
                        salt_model='auto',
                        dangles=2,
                    )
                    raw_mfe = res.structure
                    if _valid_paired(raw_mfe):
                        viz_struct_raw = raw_mfe
                        # Physical (association-included) ΔG at 25 °C: the full
                        # two-state energy that also sets Tm, i.e. the ~1.9
                        # kcal/mol bimolecular initiation penalty is INCLUDED.
                        # IDT's reported dimer ΔG excludes it; expect strider to
                        # read ~1.9 kcal/mol weaker (less negative) than IDT.
                        viz_dg = _dg_rescale(res.dH, res.dS)
                        # Bimolecular dimer Tms are routinely low or negative
                        # (a weak dimer only melts below 0 °C); that is the
                        # physically meaningful answer, so only reject
                        # non-finite / below-absolute-zero sentinels.
                        mfe_tm = round(res.tm_celsius, 1) if res.tm_celsius is not None and res.tm_celsius > -273.15 else None
                    else:
                        viz_struct_raw = None
                        viz_dg = None
                        mfe_tm = None
                except Exception:
                    viz_struct_raw = None
                    viz_dg = None
                    mfe_tm = None

                subopt_dimers: list[dict] = []
                if dimer_thermo_subopt is not None:
                    try:
                        # n is the enumeration cap, not the target: the full
                        # alignment set is needed for the partition sum below
                        # (20+20 mers yield ~40 alignments, 60+60 ~400).
                        subopt_res = dimer_thermo_subopt(
                            seq1, seq2,
                            n=3000,
                            sodium_M=mv_m,
                            magnesium_M=effective_mg,
                            material='dna',
                            strand_conc_M=oligo_conc_m,
                            salt_model='auto',
                            dangles=2,
                        )
                        for r in subopt_res:
                            subopt_dimers.append({
                                "Sequence": display_seq,
                                "DotBracket": _with_div(r.structure),
                                "DeltaG": _dg_rescale(r.dH, r.dS),
                                "Tm": round(r.tm_celsius, 1) if r.tm_celsius is not None and r.tm_celsius > -273.15 else None,
                                "BasePairs": r.n_pairs,
                            })
                    except Exception:
                        logging.exception("suboptimal dimer enumeration failed")

                # Enumeration-based dimer partition: sum the Boltzmann weights
                # of the SAME alignments (same dangles=0 two-state model) that
                # produce the displayed structures, so the ensemble ΔG, the
                # per-structure population shares, and the competition solve
                # all agree with the per-structure ΔGs. pfunc's cofold ensemble
                # was used here before, but its energy model disagrees with
                # dimer_thermo by several kcal, which made the shares
                # meaningless (MFE structure at ~0.1% of "ensemble").
                _rt_k = R_GAS * (base_temp + 273.15)
                _dimer_states: dict = {}
                for _sub in subopt_dimers:
                    if _sub.get("DeltaG") is not None:
                        _dimer_states[_sub["DotBracket"]] = float(_sub["DeltaG"])
                if viz_struct_raw is not None and viz_dg is not None:
                    _dimer_states.setdefault(_with_div(viz_struct_raw), float(viz_dg))
                _Z_dim = sum(math.exp(-_dg / _rt_k) for _dg in _dimer_states.values())
                if _Z_dim > 0:
                    ensemble_dg = round(-_rt_k * math.log(_Z_dim), 2)
                    # Association-included by construction: dimer_thermo ΔGs
                    # keep the bimolecular initiation term.
                    ensemble_dg_native = ensemble_dg
                    population_fraction = (
                        round(min(1.0, math.exp(-(viz_dg - ensemble_dg) / _rt_k)), 4)
                        if viz_dg is not None else None
                    )
            else:
                mfe_result = eng.mfe(seq1)
                raw_mfe = mfe_result.structure
                fold_seq = seq1
                display_seq = seq1
                def _with_div(s): return s

                # Only draw the MFE structure when it actually has base pairs. When the
                # MFE is flat (all dots, ΔG = 0) there is no stable structure:
                # by definition no suboptimal structure can have ΔG < 0, so we must NOT
                # fall back to a positive-ΔG fold that doesn't physically form.
                # The display policy stays, but the PARTITION still runs on the
                # flat path: past the Tm the best paired structure has a small
                # positive ΔG yet retains real Boltzmann weight, and nulling it
                # collapsed P_Hairpin to a hard zero one degree past Tm.
                if _valid_paired(raw_mfe):
                    viz_struct_raw = raw_mfe
                    viz_dg = round(float(mfe_result.energy), 2)
                else:
                    viz_struct_raw = None
                    viz_dg = None

                # Enumeration-based partition: sum the Boltzmann weights of
                # the same dangles=2 structures that are displayed, instead
                # of pfunc, whose dangle-free energy model disagrees with
                # them by ~1 kcal per structure. That mismatch used to
                # inflate Z ~8x, pushing "unfolded" to ~1% and the MFE
                # share to ~10% for marginal hairpins. gap=5 enumerates
                # every structure with non-negligible weight, including the
                # fully-open state, so Z is essentially exact. The gap is
                # anchored to the MFE, so the window is continuous across
                # the flat-MFE boundary (window [MFE, MFE+5] -> [0, 5]).
                try:
                    subs_enum = eng.subopt(fold_seq, gap=5.0, max_structures=20000)
                except Exception:
                    subs_enum = []
                _rt_uni = R_GAS * (base_temp + 273.15)
                _Z_uni = 0.0
                _neg_w = 0.0
                _best_pair_struct = None
                _best_pair_dg = None
                for _s, _e, _ in subs_enum:
                    _w = math.exp(-float(_e) / _rt_uni)
                    _Z_uni += _w
                    if float(_e) < 0.0:
                        _neg_w += _w
                    if _valid_paired(_s) and (_best_pair_dg is None or float(_e) < _best_pair_dg):
                        _best_pair_struct = _s
                        _best_pair_dg = float(_e)
                if not any("(" not in _s for _s, _, _ in subs_enum):
                    _Z_uni += 1.0  # fully-open state missing from the enumeration
                if viz_dg is not None:
                    _hairpin_w = math.exp(-viz_dg / _rt_uni)
                    _Z_uni = max(_Z_uni, _hairpin_w)
                    _neg_w = max(_neg_w, _hairpin_w)
                elif _best_pair_struct is not None:
                    _hairpin_w = math.exp(-_best_pair_dg / _rt_uni)
                    _Z_uni = max(_Z_uni, 1.0 + _hairpin_w)
                else:
                    _hairpin_w = 0.0
                    _Z_uni = max(_Z_uni, 1.0)
                if viz_dg is not None or _best_pair_struct is not None:
                    ensemble_dg = round(-_rt_uni * math.log(_Z_uni), 2)
                    # No bimolecular association term for a single strand, so no
                    # convention shift is needed here (unlike the dimer branch).
                    ensemble_dg_native = ensemble_dg
                    population_fraction = round(_hairpin_w / _Z_uni, 4)
                    # Unfolded share of the monomer ensemble: the fully-open
                    # state plus every thermodynamically unfavourable (ΔG >= 0)
                    # transient microstate. A structure with positive ΔG is a
                    # random-coil fluctuation, not a stable fold; counting these
                    # as "other folds" made weak-hairpin primers look ~80%
                    # structured when their only favorable fold is barely below
                    # 0 kcal/mol. The reported hairpin structure itself is carved
                    # out (below its Tm via _neg_w, above it by hand) so Hairpin
                    # and Unfolded never double-count it.
                    _excluded_hairpin_w = _hairpin_w if viz_dg is None else 0.0
                    population_unfolded = round(
                        max(0.0, (_Z_uni - _neg_w - _excluded_hairpin_w) / _Z_uni), 4)

                # Two-state sigmoid of the structure the cards anchor on: the
                # 25 C MFE, i.e. the SAME fold behind the displayed Local Tm
                # (strider_hairpin_analysis with structure=None folds at 25).
                # Evaluating its dH/dS at base_temp makes the Two-way strip
                # read 50% at the reported Tm by construction and decay
                # monotonically past it, independent of which fold happens to
                # be the MFE at the query temperature.
                two_state_fraction = None
                _ts = strider_hairpin_analysis(
                    fold_seq, mv_conc=mv_conc, dv_conc=mg_conc,
                    dntp_conc=dntp_conc, parameter_set=parameter_set)
                if _ts.get("tm") is not None and _ts.get("dH") is not None and _ts.get("dS") is not None:
                    _dg_ts = _ts["dH"] - (base_temp + 273.15) * (_ts["dS"] / 1000.0)
                    two_state_fraction = round(1.0 / (1.0 + math.exp(_dg_ts / _rt_uni)), 4)

                # Tm: unimolecular two-state for hairpins via hairpin_thermo.
                # Short-stem (< 3 bp) structures are reported WITH a warning
                # flag (Local_Tm_ShortStem) instead of being dropped: pre-#14
                # strider scores them directly, #14+ refuses and we recompute
                # (strider_hairpin_analysis handles both strider versions).
                def _struct_tm(structure, energy):
                    res = strider_hairpin_analysis(
                        fold_seq, mv_conc=mv_conc, dv_conc=mg_conc,
                        dntp_conc=dntp_conc, structure=structure,
                        parameter_set=parameter_set)
                    return res["tm"], res["short_stem"], res["multiloop"]

                mfe_tm, mfe_tm_short, mfe_tm_multiloop = _struct_tm(viz_struct_raw, viz_dg)

            viz_struct = _with_div(viz_struct_raw) if viz_struct_raw else None

            best_item = None
            best_idt_dg = None
            for item in data_list:
                idt_tm = item.get("thermo") or item.get("MeltingTemperature") or item.get("Tm") or item.get("tm") or item.get("MeltTemp") or item.get("MeltingTemp") or item.get("meltingTemp")
                # Same sentinel class as the ΔG guard: IDT returns absurd Tm
                # placeholders (e.g. 146888.6 °C) when a sequence cannot fold.
                try:
                    if idt_tm is not None and not (-100.0 < float(idt_tm) < 200.0):
                        idt_tm = None
                except (TypeError, ValueError):
                    pass
                item["IDT_Tm"] = idt_tm
                item["Sequence"] = display_seq
                item["Local_DeltaG"] = viz_dg
                item["Local_Tm"] = mfe_tm
                item["Local_Tm_ShortStem"] = mfe_tm_short
                item["Local_Tm_Multiloop"] = mfe_tm_multiloop
                item["Ensemble_DeltaG"] = ensemble_dg
                item["Population_Fraction"] = population_fraction
                item["Population_Unfolded"] = population_unfolded
                item["Two_State_Fraction"] = two_state_fraction
                # Association-term-kept ensemble ΔG (kept for API compat; since
                # the enumeration-based rework it equals Ensemble_DeltaG).
                item["Ensemble_DeltaG_Native"] = ensemble_dg_native
                item["SuboptDimers"] = subopt_dimers if is_dimer else []
                if idt_error is not None:
                    item["IDT_Error"] = idt_error
                if viz_struct:
                    item["Local_DotBracket"] = viz_struct
                    # Inject into DotBracket only when IDT gave no structure of
                    # its own — a plain overwrite would keep IDT's ΔG but pair it
                    # with a structure IDT never computed.
                    if not any(item.get(k) for k in (
                        "DotBracket", "AsciiStructure", "VisualPrint",
                        "asciiStructure", "visualPrint", "Bonds",
                    )):
                        item["DotBracket"] = viz_struct
                else:
                    # Strider MFE was flat (no stable structure found locally).
                    # IDT may still have returned a structure under a different
                    # key — normalize it to DotBracket so the frontend can draw it.
                    for k in ("AsciiStructure", "VisualPrint", "asciiStructure", "visualPrint"):
                        val = item.get(k)
                        if val and isinstance(val, str) and '(' in val:
                            item["DotBracket"] = val
                            break
                idt_dg = _extract_idt_delta_g(item)
                # Normalize IDT ΔG to the "DeltaG" key so the frontend can read
                # item.DeltaG regardless of which key IDT used (dG, deltaG, etc.)
                item["DeltaG"] = idt_dg
                if best_item is None or (idt_dg is not None and (best_idt_dg is None or idt_dg < best_idt_dg)):
                    best_item = item
                    best_idt_dg = idt_dg

            final_results = []
            if best_item is not None:
                final_results.append(best_item)

            if not is_dimer:
                seen = {raw_mfe}
                if viz_struct_raw:
                    seen.add(viz_struct_raw)
                # We render at most 4 suboptimal structures (added >= 4 breaks),
                # after dedup/positive-energy filters. Reuse the full
                # enumeration from the partition sum above (subs_enum); it
                # already contains every structure in the display window.
                subs = subs_enum
                added = 0
                for sub_struct, sub_energy, _ in subs:
                    if added >= 4: break
                    if sub_struct in seen: continue
                    if not _valid_paired(sub_struct): continue
                    if float(sub_energy) >= 0: continue
                    seen.add(sub_struct)
                    sub_dg = round(float(sub_energy), 2)
                    sub_tm, sub_tm_short, sub_tm_multiloop = _struct_tm(sub_struct, sub_dg)
                    final_results.append({
                        "DotBracket": _with_div(sub_struct),
                        "Sequence": display_seq,
                        "Local_DeltaG": sub_dg,
                        "Local_Tm": sub_tm,
                        "Local_Tm_ShortStem": sub_tm_short,
                        "Local_Tm_Multiloop": sub_tm_multiloop,
                        "DeltaG": None,
                        "IDT_Tm": None,
                        # Ensemble share of this structure within the full
                        # unimolecular partition (same reference as the MFE's
                        # Population_Fraction), so every displayed structure
                        # carries a comparable "% of Ensemble".
                        "Population_Fraction": (
                            min(1.0, round(math.exp(-(sub_dg - ensemble_dg) / (R_GAS * (base_temp + 273.15))), 4))
                            if ensemble_dg is not None else None
                        ),
                    })
                    added += 1
            else:
                # Expose suboptimal dimer structures (up to 4) in addition to the MFE/best item.
                seen = {viz_struct} if viz_struct else set()
                added = 0
                for sub in subopt_dimers:
                    if added >= 4: break
                    if sub.get("DotBracket") in seen: continue
                    if not _valid_paired(sub.get("DotBracket", "")): continue
                    sub["Local_DeltaG"] = sub.get("DeltaG")
                    sub["Local_Tm"] = sub.get("Tm")
                    sub["DeltaG"] = None
                    sub["IDT_Tm"] = None
                    # Ensemble share within the full dimer partition, same
                    # reference as the MFE item's Population_Fraction, so every
                    # displayed structure carries a comparable "% of Ensemble"
                    # even when the subopt enumerator ranks a structure above
                    # dimer_thermo's own MFE pick (independent searches).
                    if ensemble_dg is not None and sub["Local_DeltaG"] is not None:
                        _share = math.exp(-(sub["Local_DeltaG"] - ensemble_dg) / (R_GAS * (base_temp + 273.15)))
                        sub["Population_Fraction"] = min(1.0, round(_share, 4))
                    final_results.append(sub)
                    seen.add(sub["DotBracket"])
                    added += 1

            return final_results if is_list else final_results[0]

        m1_hairpin = add_strider_analysis(p1_seq, idt_m1_hairpin if idt_m1_hairpin is not None else [{}])
        m1_selfdimer = add_strider_analysis(p1_seq, idt_m1_selfdimer if idt_m1_selfdimer is not None else [{}], seq2=p1_seq)
        if p2_seq is not None:
            m2_hairpin = add_strider_analysis(p2_seq, idt_m2_hairpin if idt_m2_hairpin is not None else [{}])
            m2_selfdimer = add_strider_analysis(p2_seq, idt_m2_selfdimer if idt_m2_selfdimer is not None else [{}], seq2=p2_seq)
            hetero = add_strider_analysis(p1_seq, idt_hetero if idt_hetero is not None else [{}], seq2=p2_seq)
        else:
            m2_hairpin, m2_selfdimer, hetero = [{}], [{}], [{}]
    except Exception:
        logging.exception("strider-dna optimization error")
        # Fall back to raw IDT data (or empty) if Strider fails entirely.
        m1_hairpin = idt_m1_hairpin if idt_m1_hairpin is not None else [{}]
        m1_selfdimer = idt_m1_selfdimer if idt_m1_selfdimer is not None else [{}]
        m2_hairpin = idt_m2_hairpin if idt_m2_hairpin is not None else [{}]
        m2_selfdimer = idt_m2_selfdimer if idt_m2_selfdimer is not None else [{}]
        hetero = idt_hetero if idt_hetero is not None else [{}]

    # Each specific endpoint (Hairpin, SelfDimer, HeteroDimer) should return
    # DeltaG directly in its response. We use find_dg to robustly extract it
    # regardless of exact response format variations. We also return the raw data
    # for rendering visualizations on the frontend.
    def find_dg_and_raw(data):
        """Extract DeltaG and return raw data from a single-endpoint response.
        For arrays (multiple hairpins), return TOP 5 items with their individual ΔG values."""
        if not data or isinstance(data, str):
            return {"DeltaG": None, "raw": None}
        if isinstance(data, dict) and "error" in data:
            return data

        # If response is an array (multiple structures found), return TOP 5 with best DeltaG as summary
        if isinstance(data, list):
            if len(data) == 0:
                return {"DeltaG": None, "raw": data}

            # IDT-bearing items first (by IDT ΔG), then strider-only candidates
            # (by Local ΔG). Mixing both engines on one ΔG scale can rank a
            # strider-only fold above IDT's best and leave the summary empty.
            def _sort_key(item):
                idt_dg = _extract_idt_delta_g(item)
                if idt_dg is not None:
                    return (0, idt_dg)
                local_dg = item.get("Local_DeltaG")
                if local_dg is not None:
                    return (1, local_dg)
                return (2, 0.0)

            scored_items = sorted(data, key=_sort_key)
            top_items = scored_items[:5]
            top_idt_dgs = [_extract_idt_delta_g(item) for item in scored_items[:5]]
            top_local_dgs = [item.get("Local_DeltaG") for item in scored_items[:5]]
            top_idt_tms = [item.get("IDT_Tm") for item in scored_items[:5]]
            top_local_tms = [item.get("Local_Tm") for item in scored_items[:5]]
            top_local_tms_short = [bool(item.get("Local_Tm_ShortStem")) for item in scored_items[:5]]
            top_local_tms_multiloop = [bool(item.get("Local_Tm_Multiloop")) for item in scored_items[:5]]
            top_ensemble_dgs = [item.get("Ensemble_DeltaG") for item in scored_items[:5]]
            top_pop_fracs = [item.get("Population_Fraction") for item in scored_items[:5]]

            return {
                "DeltaG": top_idt_dgs[0] if top_idt_dgs else None,
                "all_DeltaG": top_idt_dgs,
                "all_Local_DeltaG": top_local_dgs,
                "all_Ensemble_DeltaG": top_ensemble_dgs,
                "all_Population_Fraction": top_pop_fracs,
                "all_IDT_Tm": top_idt_tms,
                "all_Local_Tm": top_local_tms,
                "all_Local_Tm_ShortStem": top_local_tms_short,
                "all_Local_Tm_Multiloop": top_local_tms_multiloop,
                "raw": top_items
            }

        # If response is a dict, DeltaG and Tm should be at top level
        if isinstance(data, dict):
            dg = _extract_idt_delta_g(data)
            return {
                "DeltaG": dg,
                "Ensemble_DeltaG": data.get("Ensemble_DeltaG"),
                "Population_Fraction": data.get("Population_Fraction"),
                "raw": data,
            }

        return {"DeltaG": None, "raw": None}

    def _first_field(result, key):
        """Pull a field off the MFE item of an add_strider_analysis() result,
        tolerating the non-list/non-dict shapes that function can fall back to
        on error."""
        if isinstance(result, list) and result:
            return result[0].get(key)
        if isinstance(result, dict):
            return result.get(key)
        return None

    def _competition(seq_a, seq_b, selfdimer_dg, hetero_dg, has_hetero, hairpin_pop_frac,
                     hairpin_unfolded_frac=None, monomer_a_dg=None, monomer_b_dg=None,
                     hairpin_twostate_frac=None):
        """Concentration-aware free/hairpin/self-dimer/heterodimer split via
        strider's mass-action solver. Every complex free energy must come from
        the enumeration-based partition built in add_strider_analysis (same
        energy model as the displayed structures); pfunc fallbacks are only
        used if the enumeration value is missing.
        hairpin_twostate_frac is the classic two-state sigmoid of the reported
        hairpin (from the same dH/dS as its Local Tm), exposed as
        P_Hairpin_TwoState for the Two-way strip mode.
        Returns None (rather than raising) if strider is unavailable or the
        Newton solve can't be set up, so this never breaks the rest of the
        response."""
        if selfdimer_dg is None:
            return None
        try:
            from strider.equilibrium import solve_equilibrium
            if monomer_a_dg is None:
                monomer_a_dg = eng_native.pfunc(seq_a, pair_probs=False).free_energy
            complexes = {
                "A": (["A"], monomer_a_dg),
                "AA": (["A", "A"], selfdimer_dg),
            }
            totals = {"A": oligo_conc_m}
            if has_hetero and hetero_dg is not None:
                if monomer_b_dg is None:
                    monomer_b_dg = eng_native.pfunc(seq_b, pair_probs=False).free_energy
                complexes["B"] = (["B"], monomer_b_dg)
                complexes["AB"] = (["A", "B"], hetero_dg)
                totals["B"] = oligo_conc_m
            else:
                has_hetero = False
            result = solve_equilibrium(complexes, totals, celsius=base_temp)
            total_a = totals["A"]
            p_selfdimer = 2 * result.concentrations.get("AA", 0.0) / total_a
            p_hetero = result.concentrations.get("AB", 0.0) / total_a if has_hetero else 0.0
            p_free = result.strand_free.get("A", 0.0) / total_a
            # Compose with Part B's population fractions: "of the monomer not
            # sequestered in a dimer, X% is in the reported MFE hairpin fold",
            # and Y% is fully unfolded (1/Z); the rest of the monomer pool sits
            # in other suboptimal folds.
            p_hairpin = p_free * hairpin_pop_frac if hairpin_pop_frac is not None else None
            p_unfolded = p_free * hairpin_unfolded_frac if hairpin_unfolded_frac is not None else None
            p_twostate = p_free * hairpin_twostate_frac if hairpin_twostate_frac is not None else None
            return {
                "P_Free": round(p_free, 4),
                "P_Hairpin": round(p_hairpin, 4) if p_hairpin is not None else None,
                "P_Hairpin_TwoState": round(p_twostate, 4) if p_twostate is not None else None,
                "P_Unfolded": round(p_unfolded, 4) if p_unfolded is not None else None,
                "P_SelfDimer": round(p_selfdimer, 4),
                "P_HeteroDimer": round(p_hetero, 4) if has_hetero else None,
                "Converged": bool(result.converged),
            }
        except Exception:
            logging.exception("hairpin/dimer competition solve failed")
            return None

    # All ensemble ΔGs fed into the mass-action solve come from the
    # enumeration-based partitions in add_strider_analysis (association term
    # kept), so the solve is consistent with the per-structure numbers shown
    # in the UI.
    _has_hetero = p2_seq is not None and p1_seq != p2_seq
    _hetero_ens_dg = _first_field(hetero, "Ensemble_DeltaG")
    competition_m1 = _competition(
        p1_seq, p2_seq, _first_field(m1_selfdimer, "Ensemble_DeltaG"), _hetero_ens_dg, _has_hetero,
        _first_field(m1_hairpin, "Population_Fraction"),
        _first_field(m1_hairpin, "Population_Unfolded"),
        monomer_a_dg=_first_field(m1_hairpin, "Ensemble_DeltaG"),
        monomer_b_dg=_first_field(m2_hairpin, "Ensemble_DeltaG") if p2_seq is not None else None,
        hairpin_twostate_frac=_first_field(m1_hairpin, "Two_State_Fraction"),
    )
    if p2_seq is not None:
        competition_m2 = _competition(
            p2_seq, p1_seq, _first_field(m2_selfdimer, "Ensemble_DeltaG"), _hetero_ens_dg, _has_hetero,
            _first_field(m2_hairpin, "Population_Fraction"),
            _first_field(m2_hairpin, "Population_Unfolded"),
            monomer_a_dg=_first_field(m2_hairpin, "Ensemble_DeltaG"),
            monomer_b_dg=_first_field(m1_hairpin, "Ensemble_DeltaG"),
            hairpin_twostate_frac=_first_field(m2_hairpin, "Two_State_Fraction"),
        )
    else:
        competition_m2 = None

    return {
        "m1": {
            "hairpin": find_dg_and_raw(m1_hairpin),
            "self_dimer": find_dg_and_raw(m1_selfdimer),
            "analyze": idt_m1_analyze,
            "competition": competition_m1
        },
        "m2": {
            "hairpin": find_dg_and_raw(m2_hairpin),
            "self_dimer": find_dg_and_raw(m2_selfdimer),
            "analyze": idt_m2_analyze,
            "competition": competition_m2
        },
        "pairwise": find_dg_and_raw(hetero)
    }


@app.post("/idt/token")
async def get_idt_token(request: IdtAuthRequest):
    import requests
    import base64
    import logging

    logger = logging.getLogger(__name__)

    host = _idt_host(request.idt_region)
    url = f"https://{host}/IdentityServer/connect/token"

    try:
        auth_bytes = f"{request.client_id}:{request.client_secret}".encode("utf-8")
        auth_string = base64.b64encode(auth_bytes).decode("ascii")

        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Authorization": "Basic " + auth_string,
            "Accept": "application/json"
        }

        payload = {
            "grant_type": "password",
            "scope": "test",
            "username": request.username,
            "password": request.password,
        }

        logger.info("Requesting IDT token for user %s on region %s", request.username, request.idt_region)
        response = requests.post(url, data=payload, headers=headers, timeout=15)

        if not response.ok:
            logger.warning("IDT token request failed for %s on %s: %s %s", request.username, request.idt_region, response.status_code, response.text[:500])
            try:
                err_data = response.json()
                detail = err_data.get("error_description") or err_data.get("error") or response.text
            except Exception:
                detail = response.text
            raise HTTPException(status_code=response.status_code, detail=f"IDT Auth Error: {detail}")

        return response.json()

    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        logger.exception("IDT token request raised exception for %s on %s", request.username, request.idt_region)
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/idt/analyze")
async def analyze_idt_oligos(request: IdtAnalyzeRequest):
    import requests
    session = requests.Session()
    session.headers.update({
        "Authorization": f"Bearer {request.token}",
        "Content-Type": "application/json",
        "Accept": "application/json"
    })
    host = _idt_host(request.idt_region)
    base_url = f"https://{host}/restapi/v1/OligoAnalyzer"

    # Limit concurrency to avoid being flagged/throttled by IDT
    semaphore = asyncio.Semaphore(3)

    def hit_idt(endpoint, seq1, seq2=None):
        url = f"{base_url}/{endpoint}"
        params = {}
        # Default payload with salt parameters for all structure types
        payload = {
            "NaConc": request.mv_conc,
            "MgConc": request.mg_conc,
            "dNTPsConc": request.dntp_conc,
            "OligoConc": request.oligo_conc,
            "NucleotideType": "DNA"
        }

        if endpoint == "Hairpin":
            payload["Sequence"] = seq1
            # IDT's web OligoAnalyzer defaults the hairpin folding temperature to
            # 25 °C. Match it so our ΔG/Tm correspond to the website's values.
            payload["FoldingTemp"] = request.temp if hasattr(request, "temp") and request.temp is not None else 25.0
        elif endpoint == "SelfDimer" or endpoint == "HeteroDimer":
            # Pass sequences precisely as 'primary' and 'secondary' query params for proper IDT binding
            params = {"primary": seq1}
            if seq2: params["secondary"] = seq2
            # Note: Dimers often also expect salt params in the body for ΔG calculation
        elif endpoint == "Analyze":
            payload["Sequence"] = seq1

        # Log the exact request for the Hairpin endpoint so users can compare
        # with the IDT website's OligoAnalyzer settings.
        if endpoint == "Hairpin":
            logging.info(
                "IDT Hairpin request — seq=%s NaConc=%s MgConc=%s dNTPsConc=%s OligoConc=%s FoldingTemp=%s",
                seq1, request.mv_conc, request.mg_conc, request.dntp_conc, request.oligo_conc,
                payload.get("FoldingTemp"),
            )

        try:
            # All IDT endpoints typically require POST
            response = session.post(url, json=payload, params=params, timeout=30)

            if not response.ok:
                return {"error": f"IDT {endpoint} Error: {response.status_code} - {response.text}"}
            result = response.json()
            if endpoint == "Hairpin":
                logging.info("IDT Hairpin response — %s", json.dumps(result)[:500])
            return result
        except Exception as e:
            return {"error": str(e)}

    # Use SPECIFIC endpoints for each analysis type in PARALLEL to prevent extreme timeouts.
    async def hit_idt_async(endpoint, seq1, seq2=None):
        async with semaphore:
            return await asyncio.to_thread(hit_idt, endpoint, seq1, seq2)

    try:
        results = await asyncio.gather(
            hit_idt_async("Hairpin", request.p1_seq),
            hit_idt_async("SelfDimer", request.p1_seq),
            hit_idt_async("Analyze", request.p1_seq),
            hit_idt_async("Hairpin", request.p2_seq),
            hit_idt_async("SelfDimer", request.p2_seq),
            hit_idt_async("Analyze", request.p2_seq),
            hit_idt_async("HeteroDimer", request.p1_seq, request.p2_seq)
        )
        m1_hairpin, m1_selfdimer, m1_analyze, m2_hairpin, m2_selfdimer, m2_analyze, hetero = results
    except Exception as e:
        return {"error": f"Parallel execution failed: {str(e)}"}

    # _run_strider_analysis now issues several extra ThermoEngine.pfunc()/
    # solve_equilibrium() calls (ensemble ΔG + competition) on top of the
    # existing mfe/subopt work — run it off the event loop like the IDT calls
    # above, so one slow request can't stall every other concurrent request.
    return await asyncio.to_thread(
        _run_strider_analysis,
        p1_seq=request.p1_seq,
        p2_seq=request.p2_seq,
        mv_conc=request.mv_conc,
        mg_conc=request.mg_conc,
        dntp_conc=request.dntp_conc,
        oligo_conc=getattr(request, "oligo_conc", 0.25),
        base_temp=request.temp if hasattr(request, "temp") and request.temp is not None else 25.0,
        parameter_set=getattr(request, "parameter_set", "mathews2004-dna"),
        idt_m1_hairpin=m1_hairpin,
        idt_m1_selfdimer=m1_selfdimer,
        idt_m1_analyze=m1_analyze,
        idt_m2_hairpin=m2_hairpin,
        idt_m2_selfdimer=m2_selfdimer,
        idt_m2_analyze=m2_analyze,
        idt_hetero=hetero,
    )


class StriderAnalyzeRequest(BaseModel):
    p1_seq: str
    p2_seq: Optional[str] = None
    mg_conc: float = 10.0
    mv_conc: float = 50.0
    dntp_conc: float = 0.8
    oligo_conc: float = 0.25
    parameter_set: str = "mathews2004-dna"  # "mathews2004-dna" (matches IDT) or "native" (SantaLucia 2004)


@app.post("/strider/analyze")
def analyze_strider_oligos(request: StriderAnalyzeRequest):
    """Local-only strider-dna folding analysis (hairpin, self-dimer, hetero-dimer).

    No IDT API call, no credentials needed.  Returns the same {m1, m2, pairwise}
    shape as /idt/analyze, but with IDT-specific fields (DeltaG, IDT_Tm) null
    and only Strider fields (Local_DeltaG, Local_Tm, Local_DotBracket) populated.
    When p2_seq is omitted, only m1 (hairpin + self-dimer) is computed.
    """
    return _run_strider_analysis(
        p1_seq=request.p1_seq,
        p2_seq=request.p2_seq,
        mv_conc=request.mv_conc,
        mg_conc=request.mg_conc,
        dntp_conc=request.dntp_conc,
        oligo_conc=request.oligo_conc,
        parameter_set=getattr(request, "parameter_set", "mathews2004-dna"),
    )


class StriderCompetitionRequest(BaseModel):
    p1_seq: str
    p2_seq: Optional[str] = None
    mg_conc: float = 10.0
    mv_conc: float = 50.0
    dntp_conc: float = 0.8
    oligo_conc: float = 0.25
    temp: float = 25.0
    parameter_set: str = "mathews2004-dna"


@app.post("/strider/competition")
def analyze_strider_competition(request: StriderCompetitionRequest):
    """Equilibrium population split recomputed at an arbitrary temperature.

    Runs the same Strider pipeline as /strider/analyze (folding, ensemble
    ΔGs, mass-action solve) at ``temp`` °C and returns only the competition
    dicts, so the UI can preview the equilibrium strips at e.g. the annealing
    temperature while the rest of the panel stays anchored at 25 °C.
    """
    result = _run_strider_analysis(
        p1_seq=request.p1_seq,
        p2_seq=request.p2_seq,
        mv_conc=request.mv_conc,
        mg_conc=request.mg_conc,
        dntp_conc=request.dntp_conc,
        oligo_conc=request.oligo_conc,
        base_temp=request.temp,
        parameter_set=request.parameter_set,
    )
    m1 = result.get("m1") or {}
    m2 = result.get("m2") or {}
    return {
        "m1": {"competition": m1.get("competition")},
        "m2": {"competition": m2.get("competition")},
    }


class StriderRenderRequest(BaseModel):
    sequence: str
    dot_bracket: str
    view: Literal["structure", "arc"] = "structure"
    # "identity" colors each base by its letter (Oligool-style A/C/G/T palette,
    # strider's color="nt"); "structure" colors by structural element (stem,
    # hairpin loop, interior loop, multiloop, exterior).
    color: Literal["identity", "structure"] = "identity"
    # "dark" renders with a zinc-900-style figure background and light text so
    # the SVG blends into Oligool's dark mode instead of a white card.
    theme: Literal["light", "dark"] = "light"


# Dark-mode rcParams layered on top of strider's own style context.  The base /
# backbone / rung colors strider draws with are mid-tone and legible on both
# backgrounds, so only the figure background, text and tick colors need to flip.
_STRIDER_DARK_RC = {
    "figure.facecolor": "#27272a",   # zinc-800, the dark panel background
    "axes.facecolor": "#27272a",
    "savefig.facecolor": "#27272a",
    "text.color": "#e4e4e7",         # zinc-200
    "axes.labelcolor": "#e4e4e7",
    "axes.edgecolor": "#52525b",     # zinc-600
    "xtick.color": "#a1a1aa",        # zinc-400
    "ytick.color": "#a1a1aa",
}

# Light theme stated explicitly (matplotlib defaults) rather than relying on
# whatever the process-global rcParams happen to be: this endpoint runs in
# Starlette's threadpool, where overlapping matplotlib.rc_context calls from
# concurrent requests can restore each other's snapshots out of order and
# leave the globals stuck dark.  Both themes are therefore applied through an
# explicit rc_context, and the whole render is serialized by a lock so the
# contexts can never interleave in the first place.
_STRIDER_LIGHT_RC = {
    "figure.facecolor": "white",
    "axes.facecolor": "white",
    "savefig.facecolor": "white",
    "text.color": "black",
    "axes.labelcolor": "black",
    "axes.edgecolor": "black",
    "xtick.color": "black",
    "ytick.color": "black",
}

_STRIDER_RENDER_LOCK = _threading.Lock()


@app.post("/strider/render")
def render_strider_svg(request: StriderRenderRequest):
    """Render a secondary structure as an SVG figure via strider.viz (matplotlib).

    Draws anything the frontend's built-in HairpinSVG/DimerSVG cannot:
    branched multiloops, pseudoknots and '&' two-strand dimers.  The frontend
    keeps its built-in renderers as the fallback whenever this endpoint
    fails, so any error here just means "use the backup".
    """
    seq = request.sequence.strip().upper().replace("+", "&")
    db = request.dot_bracket.strip()
    if not seq or not db:
        raise HTTPException(status_code=400, detail="sequence and dot_bracket are required")
    if any(ch not in set("ACGTU&") for ch in seq):
        raise HTTPException(status_code=400, detail="sequence contains non-nucleotide characters")
    if any(ch not in set("()[]{}<>.&+") for ch in db):
        raise HTTPException(status_code=400, detail="dot_bracket contains unsupported characters")
    if len(seq) != len(db):
        raise HTTPException(status_code=400, detail="sequence and dot_bracket length mismatch")
    if db.count("(") == 0 and db.count("[") == 0 and db.count("{") == 0 and db.count("<") == 0:
        raise HTTPException(status_code=400, detail="dot_bracket has no base pairs")
    try:
        import io
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from strider.viz import style
        from strider.viz.arc import arc_diagram
        from strider.viz.structure2d import draw_complex, draw_structure
        theme_rc = _STRIDER_DARK_RC if request.theme == "dark" else _STRIDER_LIGHT_RC
        # Serialize the whole render: rcParams are process-global, so
        # concurrent rc_contexts here could restore each other's snapshots
        # out of order and corrupt the theme for every later request.
        with _STRIDER_RENDER_LOCK:
            with style.style_context(), matplotlib.rc_context(theme_rc):
                base_color = "nt" if request.color == "identity" else "structure"
                if request.view == "arc":
                    ax = arc_diagram(seq, db)
                elif "&" in seq:
                    ax = draw_complex(seq, db, color=base_color)
                else:
                    ax = draw_structure(seq, db, color=base_color)
                buf = io.StringIO()
                ax.figure.savefig(buf, format="svg")
                plt.close(ax.figure)
            svg = buf.getvalue()
            if request.theme == "dark":
                # Position-number labels are hardcoded mid-gray in strider.viz
                # (structure2d.py); brighten them for the dark background.
                svg = svg.replace("#555555", "#a1a1aa")
        return {"svg": svg}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"render failed: {exc}")


# ────────────────────────────────────────────────────────────────
# Flanking Primers Design  (ported from Primerool)
# ────────────────────────────────────────────────────────────────
class FlankingPrimerParams(BaseModel):
    # The full raw sequence window as used in QueryViewer
    full_seq: str
    # Absolute oligo coordinates in full_seq (0-based, end-exclusive)
    oligo_start: int   # start of leftmost oligo
    oligo_end: int     # end   of rightmost oligo
    # How many bp upstream/downstream of the oligo to include as the design window
    flank_window: int = 200
    # Basic Primer3 constraints
    opt_size: int = 20
    min_size: int = 16
    max_size: int = 27
    opt_tm: float = 58.0
    min_tm: float = 57.0
    max_tm: float = 67.0
    min_gc: float = 20.0
    max_gc: float = 80.0
    num_return: int = 5
    # Thermodynamics (for analyze_primer)
    mv_conc: float = 50.0
    dv_conc: float = 3
    dntp_conc: float = 0.8
    dna_conc: float = 400.0
    
    # Manual Regions (Optional)
    manual_left_start: Optional[int] = None
    manual_left_end: Optional[int] = None
    manual_right_start: Optional[int] = None
    manual_right_end: Optional[int] = None
    # Excluded Regions (Optional): absolute [start, end) ranges primers must not overlap
    excluded_regions: List[List[int]] = []
    engine: Literal["primer3", "strider"] = "primer3"


# Dragging a MOLigo re-fires this endpoint for every intermediate position, so
# identical payloads are served from a small thread-safe cache.  The endpoint
# itself is a sync def: FastAPI runs it in a threadpool, keeping the event loop
# (all other endpoints) responsive while primer3 crunches.
_primer_design_cache: "OrderedDict[str, dict]" = OrderedDict()
_primer_design_cache_lock = _threading.Lock()
_PRIMER_DESIGN_CACHE_MAX = 32


def _design_single_side_strider(flank_seq, *, is_left, min_size, max_size, min_gc, max_gc,
                                opt_size, min_tm, opt_tm, max_tm, therm_kwargs, num_candidates=25):
    from Bio.Seq import Seq
    from strider.thermo.dimer_thermo import dimer_thermo

    mv = therm_kwargs["mv_conc"]
    dv = therm_kwargs["dv_conc"]
    dntp = therm_kwargs["dntp_conc"]
    dna = therm_kwargs["dna_conc"]
    sodium_m = mv / 1000.0
    magnesium_m = max(0.0, dv - dntp) / 1000.0

    considered = 0
    ok_tm = 0
    survivors = []
    n = len(flank_seq)
    for length in range(min_size, max_size + 1):
        for start in range(0, n - length + 1):
            sub = flank_seq[start:start + length]
            considered += 1
            gc = 100.0 * sum(1 for b in sub if b in "GC") / len(sub)
            if not (min_gc <= gc <= max_gc):
                continue
            tm = strider_duplex_tm(sub, mv_conc=mv, dv_conc=dv, dntp_conc=dntp, dna_conc=dna)
            if tm is None:
                continue
            if not (min_tm <= tm <= max_tm):
                continue
            ok_tm += 1
            score = 10 * abs(tm - opt_tm) + abs(length - opt_size)
            survivors.append((score, start, length, sub, tm))

    survivors.sort(key=lambda c: c[0])
    finalists = survivors[:num_candidates]

    eng = _thermo_engine_cached('dna', 25.0, sodium_m, magnesium_m)
    folded = []
    for score, start, length, sub, tm in finalists:
        primer_seq = str(Seq(sub).reverse_complement()) if not is_left else sub
        hairpin_dg = 0.0
        try:
            mfe = eng.mfe(primer_seq)
            hairpin_dg = round(float(mfe.energy), 2)
        except Exception:
            hairpin_dg = 0.0
        homodimer_dg = 0.0
        homodimer_tm = None
        try:
            res = dimer_thermo(primer_seq, primer_seq, sodium_M=sodium_m, magnesium_M=magnesium_m,
                               material='dna', structure=None, strand_conc_M=dna / 1e9, salt_model='auto',
                               dangles=2)
            # Reported value is the physical (association-included) ΔG, same
            # convention as Local_DeltaG everywhere else. The scoring penalty
            # below keeps using the initiation-stripped value so the candidate
            # ranking is unchanged from the original calibration.
            homodimer_dg = round(_dg_rescale(res.dH, res.dS), 2)
            homodimer_dg_stripped = _dg_rescale_dimer(res.dH, res.dS)
            homodimer_tm = round(res.tm_celsius, 1) if res.tm_celsius is not None and res.tm_celsius > -273.15 else None
        except Exception:
            homodimer_dg = 0.0
            homodimer_dg_stripped = 0.0
        penalty = 2 * max(0, 3 + hairpin_dg) + 1 * max(0, 6 + homodimer_dg_stripped)
        folded.append((score + penalty, start, length, primer_seq, tm, hairpin_dg, homodimer_dg, homodimer_tm))

    folded.sort(key=lambda c: c[0])
    return {
        "candidates": [
            {"start": c[1], "length": c[2], "sequence": c[3], "tm": c[4],
             "hairpin_dg": c[5], "homodimer_dg": c[6], "homodimer_tm": c[7]}
            for c in folded
        ],
        "considered": considered,
        "ok_tm": ok_tm,
        "folded": len(folded),
    }


@app.post("/flanking_primers/design")
def design_flanking_primers(req: FlankingPrimerParams):
    try:
        import primer3
    except ImportError:
        raise HTTPException(status_code=500, detail="primer3-py not installed")

    if req.engine == "strider" and _strider_melting_temperature is None:
        raise HTTPException(status_code=503, detail="Strider engine requested but strider-dna is unavailable")

    _cache_key = json.dumps(req.model_dump(), sort_keys=True)
    with _primer_design_cache_lock:
        _hit = _primer_design_cache.get(_cache_key)
        if _hit is not None:
            _primer_design_cache.move_to_end(_cache_key)
            return _hit

    seq = req.full_seq.upper().replace(" ", "").replace("\n", "")
    n   = len(seq)

    if req.oligo_start < 0 or req.oligo_end > n or req.oligo_start >= req.oligo_end:
        raise HTTPException(status_code=400, detail="Invalid oligo coordinates")

    # Upstream = left flank
    if req.manual_left_start is not None and req.manual_left_end is not None:
        up_start = req.manual_left_start
        up_end = req.manual_left_end
    else:
        up_start = max(0, req.oligo_start - req.flank_window)
        up_end = req.oligo_start
    upstream = seq[up_start:up_end]

    # Downstream = right flank
    if req.manual_right_start is not None and req.manual_right_end is not None:
        down_start = req.manual_right_start
        down_end = req.manual_right_end
    else:
        down_start = req.oligo_end
        down_end = min(n, req.oligo_end + req.flank_window)
    downstream = seq[down_start:down_end]

    therm = {
        "mv_conc":   req.mv_conc,
        "dv_conc":   req.dv_conc,
        "dntp_conc": req.dntp_conc,
        "dna_conc":  req.dna_conc,
    }

    excluded = sorted(
        (int(r[0]), int(r[1])) for r in req.excluded_regions if len(r) == 2 and int(r[1]) > int(r[0])
    )

    def _is_excluded(start, end):
        return any(start < xe and xs < end for xs, xe in excluded)

    def _p3_excluded_region(win_start, win_end):
        regions = []
        for xs, xe in excluded:
            s = max(xs, win_start)
            e = min(xe, win_end)
            if e > s:
                regions.append([s - win_start, e - s])
        return regions or None

    overlap_buffer_factor = 5
    primers_request_count = req.num_return * overlap_buffer_factor

    p3_global = {
        "PRIMER_OPT_SIZE":            req.opt_size,
        "PRIMER_MIN_SIZE":            req.min_size,
        "PRIMER_MAX_SIZE":            req.max_size,
        "PRIMER_OPT_TM":              req.opt_tm,
        "PRIMER_MIN_TM":              req.min_tm,
        "PRIMER_MAX_TM":              req.max_tm,
        "PRIMER_MIN_GC":              req.min_gc,
        "PRIMER_MAX_GC":              req.max_gc,
        "PRIMER_NUM_RETURN":          primers_request_count,
        "PRIMER_EXPLAIN_FLAG":        1,
        "PRIMER_PICK_INTERNAL_OLIGO": 0,
        "PRIMER_SALT_MONOVALENT":     req.mv_conc,
        "PRIMER_SALT_DIVALENT":       req.dv_conc,
        "PRIMER_DNTP_CONC":           req.dntp_conc,
        "PRIMER_DNA_CONC":            req.dna_conc,
        "PRIMER_TM_FORMULA":          1,
        "PRIMER_SALT_CORRECTIONS":    1,
    }

    def _round(x, nd=1):
        if x is None: return None
        try: return round(float(x), nd)
        except (ValueError, TypeError): return None

    def _gc(s):
        s = (s or "").upper()
        if not s: return 0.0
        return 100.0 * sum(1 for b in s if b in "GC") / len(s)

    def _analyze(s):
        kwargs = {k: therm[k] for k in ["mv_conc", "dv_conc", "dntp_conc", "dna_conc"]}
        try: tm = primer3.bindings.calc_tm(s, **kwargs)
        except TypeError: tm = primer3.bindings.calc_tm(s)
        try: hp = primer3.bindings.calc_hairpin(s, temp_c=25.0, **kwargs)
        except TypeError: hp = primer3.bindings.calc_hairpin(s)
        try: hd = primer3.bindings.calc_homodimer(s, temp_c=25.0, **kwargs)
        except TypeError: hd = primer3.bindings.calc_homodimer(s)
        _hp_strider = strider_hairpin_analysis(s, mv_conc=kwargs["mv_conc"], dv_conc=kwargs["dv_conc"], dntp_conc=kwargs["dntp_conc"])
        return {
            "sequence":   s,
            "length":     len(s),
            "gc_percent": _round(_gc(s), 1),
            "tm":         _round(tm, 1),
            "tm_strider": strider_duplex_tm(s, **kwargs),
            "hairpin":  {"structure_found": bool(getattr(hp, "structure_found", False)), "tm": _round(getattr(hp, "tm", None), 1), "dg": _round((getattr(hp, "dg", None) or 0) / 1000, 2), "tm_strider": _hp_strider["tm"], "tm_strider_short_stem": _hp_strider["short_stem"]},
            "homodimer":{"structure_found": bool(getattr(hd, "structure_found", False)), "tm": _round(getattr(hd, "tm", None), 1), "dg": _round((getattr(hd, "dg", None) or 0) / 1000, 2)},
        }

    def _pick_diverse_primers(primers, max_count, min_gap=0):
        picked = []
        picked_set = set()

        for idx, p in enumerate(primers):
            interval = p.get("interval")
            if not interval or len(interval) < 2:
                continue
            s, e = interval[0], interval[1]
            overlaps = False
            for q in picked:
                qs, qe = q["interval"][0], q["interval"][1]
                if e <= qs:
                    if qs - e < min_gap:
                        overlaps = True
                        break
                elif qe <= s:
                    if s - qe < min_gap:
                        overlaps = True
                        break
                else:
                    overlaps = True
                    break
            if not overlaps:
                picked.append(p)
                picked_set.add(idx)
                if len(picked) >= max_count:
                    return picked

        for idx, p in enumerate(primers):
            if idx in picked_set:
                continue
            picked.append(p)
            if len(picked) >= max_count:
                break
        return picked

    results = {"forward": {"num_returned": 0, "primers": [], "explain": ""},
               "reverse": {"num_returned": 0, "primers": [], "explain": ""},
               "pair_metrics": None}

    # ── FORWARD (Left flank → picks LEFT primer from last flank_window bp) ──
    if req.engine == "strider" and upstream and len(upstream) >= req.min_size:
        sres = _design_single_side_strider(upstream, is_left=True, min_size=req.min_size,
                    max_size=req.max_size, min_gc=req.min_gc, max_gc=req.max_gc,
                    opt_size=req.opt_size, min_tm=req.min_tm, opt_tm=req.opt_tm, max_tm=req.max_tm,
                    therm_kwargs=therm, num_candidates=25)
        results["forward"]["explain"] = f"strider: {sres['considered']} considered, {sres['ok_tm']} ok tm, {sres['folded']} folded"
        for cand in sres["candidates"][:primers_request_count]:
            abs_start = up_start + cand["start"]
            if _is_excluded(abs_start, abs_start + cand["length"]):
                continue
            a = _analyze(cand["sequence"])
            a["interval"] = [abs_start, abs_start + cand["length"]]
            a["position"] = [cand["start"], cand["length"]]
            a["primer3"] = {
                "tm": a["tm"], "gc_percent": a["gc_percent"],
                "self_any": None, "self_end": None, "hairpin_th": None,
            }
            a["strider"] = {"hairpin_dg": cand["hairpin_dg"], "homodimer_dg": cand["homodimer_dg"], "homodimer_tm": cand["homodimer_tm"]}
            results["forward"]["primers"].append(a)
        results["forward"]["primers"] = _pick_diverse_primers(
            results["forward"]["primers"], req.num_return, min_gap=0)
        results["forward"]["num_returned"] = len(results["forward"]["primers"])
    elif upstream and len(upstream) >= req.min_size:
        up_args = dict(p3_global)
        up_args.update({"PRIMER_PICK_LEFT_PRIMER": 1, "PRIMER_PICK_RIGHT_PRIMER": 0,
                        "PRIMER_PRODUCT_SIZE_RANGE": [[50, 50000]]})
        up_seq_args = {"SEQUENCE_ID": "upstream", "SEQUENCE_TEMPLATE": upstream,
                       "SEQUENCE_INCLUDED_REGION": [0, len(upstream)]}
        up_exclude = _p3_excluded_region(up_start, up_start + len(upstream))
        if up_exclude:
            up_seq_args["SEQUENCE_EXCLUDE_REGION"] = up_exclude
        up_res = primer3.design_primers(up_seq_args, up_args)
        n_l = int(up_res.get("PRIMER_LEFT_NUM_RETURNED", 0) or 0)
        results["forward"]["num_returned"] = n_l
        results["forward"]["explain"] = up_res.get("PRIMER_LEFT_EXPLAIN", "")
        for i in range(min(primers_request_count, n_l)):
            s   = up_res.get(f"PRIMER_LEFT_{i}_SEQUENCE")
            pos = up_res.get(f"PRIMER_LEFT_{i}")
            a   = _analyze(s)
            if pos:
                start, length = int(pos[0]), int(pos[1])
                # Convert local upstream coords → absolute coords in full_seq
                abs_start = up_start + start
                if _is_excluded(abs_start, abs_start + length):
                    continue
                a["interval"] = [abs_start, abs_start + length]
                a["position"] = [start, length]
            a["primer3"] = {
                "tm":         _round(up_res.get(f"PRIMER_LEFT_{i}_TM"), 1),
                "gc_percent": _round(up_res.get(f"PRIMER_LEFT_{i}_GC_PERCENT"), 1),
                "self_any":   _round(up_res.get(f"PRIMER_LEFT_{i}_SELF_ANY"), 1),
                "self_end":   _round(up_res.get(f"PRIMER_LEFT_{i}_SELF_END"), 1),
                "hairpin_th": _round(up_res.get(f"PRIMER_LEFT_{i}_HAIRPIN_TH"), 1),
            }
            results["forward"]["primers"].append(a)
        results["forward"]["primers"] = _pick_diverse_primers(
            results["forward"]["primers"], req.num_return, min_gap=0)
        results["forward"]["num_returned"] = len(results["forward"]["primers"])

    # ── REVERSE (Right flank → picks RIGHT primer from first flank_window bp) ──
    if req.engine == "strider" and downstream and len(downstream) >= req.min_size:
        sres = _design_single_side_strider(downstream, is_left=False, min_size=req.min_size,
                    max_size=req.max_size, min_gc=req.min_gc, max_gc=req.max_gc,
                    opt_size=req.opt_size, min_tm=req.min_tm, opt_tm=req.opt_tm, max_tm=req.max_tm,
                    therm_kwargs=therm, num_candidates=25)
        results["reverse"]["explain"] = f"strider: {sres['considered']} considered, {sres['ok_tm']} ok tm, {sres['folded']} folded"
        for cand in sres["candidates"][:primers_request_count]:
            abs_start = down_start + cand["start"]
            if _is_excluded(abs_start, abs_start + cand["length"]):
                continue
            a = _analyze(cand["sequence"])
            a["interval"] = [abs_start, abs_start + cand["length"]]
            a["position"] = [cand["start"], cand["length"]]
            a["primer3"] = {
                "tm": a["tm"], "gc_percent": a["gc_percent"],
                "self_any": None, "self_end": None, "hairpin_th": None,
            }
            a["strider"] = {"hairpin_dg": cand["hairpin_dg"], "homodimer_dg": cand["homodimer_dg"], "homodimer_tm": cand["homodimer_tm"]}
            results["reverse"]["primers"].append(a)
        results["reverse"]["primers"] = _pick_diverse_primers(
            results["reverse"]["primers"], req.num_return, min_gap=0)
        results["reverse"]["num_returned"] = len(results["reverse"]["primers"])
    elif downstream and len(downstream) >= req.min_size:
        down_args = dict(p3_global)
        down_args.update({"PRIMER_PICK_LEFT_PRIMER": 0, "PRIMER_PICK_RIGHT_PRIMER": 1,
                          "PRIMER_PRODUCT_SIZE_RANGE": [[50, 50000]]})
        down_seq_args = {"SEQUENCE_ID": "downstream", "SEQUENCE_TEMPLATE": downstream,
                         "SEQUENCE_INCLUDED_REGION": [0, len(downstream)]}
        down_exclude = _p3_excluded_region(down_start, down_start + len(downstream))
        if down_exclude:
            down_seq_args["SEQUENCE_EXCLUDE_REGION"] = down_exclude
        down_res = primer3.design_primers(down_seq_args, down_args)
        n_r = int(down_res.get("PRIMER_RIGHT_NUM_RETURNED", 0) or 0)
        results["reverse"]["num_returned"] = n_r
        results["reverse"]["explain"] = down_res.get("PRIMER_RIGHT_EXPLAIN", "")
        for i in range(min(primers_request_count, n_r)):
            s   = down_res.get(f"PRIMER_RIGHT_{i}_SEQUENCE")
            pos = down_res.get(f"PRIMER_RIGHT_{i}")
            a   = _analyze(s)
            if pos:
                right_end, length = int(pos[0]), int(pos[1])
                local_start = right_end - length + 1
                abs_start = down_start + local_start
                if _is_excluded(abs_start, abs_start + length):
                    continue
                a["interval"] = [abs_start, abs_start + length]
                a["position"] = [local_start, length]
            a["primer3"] = {
                "tm":         _round(down_res.get(f"PRIMER_RIGHT_{i}_TM"), 1),
                "gc_percent": _round(down_res.get(f"PRIMER_RIGHT_{i}_GC_PERCENT"), 1),
                "self_any":   _round(down_res.get(f"PRIMER_RIGHT_{i}_SELF_ANY"), 1),
                "self_end":   _round(down_res.get(f"PRIMER_RIGHT_{i}_SELF_END"), 1),
                "hairpin_th": _round(down_res.get(f"PRIMER_RIGHT_{i}_HAIRPIN_TH"), 1),
            }
            results["reverse"]["primers"].append(a)
        results["reverse"]["primers"] = _pick_diverse_primers(
            results["reverse"]["primers"], req.num_return, min_gap=0)
        results["reverse"]["num_returned"] = len(results["reverse"]["primers"])

    # ── Pair heterodimer QC ──
    if results["forward"]["primers"] and results["reverse"]["primers"]:
        f0 = results["forward"]["primers"][0]["sequence"]
        r0 = results["reverse"]["primers"][0]["sequence"]
        kwargs = {k: therm[k] for k in ["mv_conc", "dv_conc", "dntp_conc", "dna_conc"]}
        try: het = primer3.bindings.calc_heterodimer(f0, r0, **kwargs)
        except TypeError: het = primer3.bindings.calc_heterodimer(f0, r0)
        results["pair_metrics"] = {
            "heterodimer": {
                "structure_found": bool(getattr(het, "structure_found", False)),
                # Same sentinel-only rule as the Strider dimer Tms: weak dimers
                # legitimately melt far below 0 °C; only reject non-finite /
                # below-absolute-zero sentinels.
                "tm": _round(getattr(het, "tm", None), 1) if getattr(het, "tm", None) is not None and float(getattr(het, "tm", None)) > -273.15 else None,
                "dg": _round((getattr(het, "dg", None) or 0) / 1000, 2),
            }
        }
        if req.engine == "strider":
            from strider.thermo.dimer_thermo import dimer_thermo as _strider_dimer
            _mv_m = req.mv_conc / 1000.0
            _mg_m = max(0.0, req.dv_conc - req.dntp_conc) / 1000.0
            try:
                _sd = _strider_dimer(f0, r0, sodium_M=_mv_m, magnesium_M=_mg_m,
                                     material='dna', structure=None,
                                     strand_conc_M=req.dna_conc / 1e9, salt_model='auto')
                results["pair_metrics"]["strider_heterodimer"] = {
                    "dg": round(_dg_rescale(_sd.dH, _sd.dS), 2),
                    "tm": round(_sd.tm_celsius, 1) if _sd.tm_celsius is not None and _sd.tm_celsius > -273.15 else None,
                }
            except Exception:
                results["pair_metrics"]["strider_heterodimer"] = {"dg": None, "tm": None}

    if req.engine == "strider":
        results["engine"] = "strider"

    with _primer_design_cache_lock:
        _primer_design_cache[_cache_key] = results
        _primer_design_cache.move_to_end(_cache_key)
        while len(_primer_design_cache) > _PRIMER_DESIGN_CACHE_MAX:
            _primer_design_cache.popitem(last=False)
    return results


class PrimerAnalyzeRequest(BaseModel):
    sequence: str
    mv_conc: float = 50.0
    dv_conc: float = 3.0
    dntp_conc: float = 0.8
    dna_conc: float = 400.0


@app.post("/primers/analyze")
async def analyze_primer_sequence(req: PrimerAnalyzeRequest):
    """Return Primer3 Tm, GC%, hairpin and homodimer for a single primer sequence.

    This endpoint powers the manual primer-selection path in the frontend so that
    the displayed "P3 Tm" is the real Primer3 thermodynamic Tm instead of a
    simple GC-based approximation.
    """
    try:
        import primer3
    except ImportError:
        raise HTTPException(status_code=500, detail="primer3-py not installed")

    s = req.sequence.upper().replace(" ", "").replace("\n", "")
    if not s:
        raise HTTPException(status_code=400, detail="Sequence is empty")

    kwargs = {
        "mv_conc": req.mv_conc,
        "dv_conc": req.dv_conc,
        "dntp_conc": req.dntp_conc,
        "dna_conc": req.dna_conc,
    }

    try:
        tm = primer3.bindings.calc_tm(s, **kwargs)
    except TypeError:
        tm = primer3.bindings.calc_tm(s)
    try:
        hp = primer3.bindings.calc_hairpin(s, temp_c=25.0, **kwargs)
    except TypeError:
        hp = primer3.bindings.calc_hairpin(s)
    try:
        hd = primer3.bindings.calc_homodimer(s, temp_c=25.0, **kwargs)
    except TypeError:
        hd = primer3.bindings.calc_homodimer(s)

    gc = 100.0 * sum(1 for b in s if b in "GC") / len(s)

    def _round(x, nd=1):
        if x is None:
            return None
        try:
            return round(float(x), nd)
        except (ValueError, TypeError):
            return None

    return {
        "sequence": s,
        "length": len(s),
        "gc_percent": _round(gc, 1),
        "tm": _round(tm, 1),
        "tm_strider": strider_duplex_tm(s, **kwargs),
        "hairpin": {
            "structure_found": bool(getattr(hp, "structure_found", False)),
            "tm": _round(getattr(hp, "tm", None), 1) if getattr(hp, "tm", None) is not None and -50.0 < float(getattr(hp, "tm", None)) < 200.0 else None,
            "dg": _round((getattr(hp, "dg", None) or 0) / 1000, 2),
        },
        "homodimer": {
            "structure_found": bool(getattr(hd, "structure_found", False)),
            "tm": _round(getattr(hd, "tm", None), 1) if getattr(hd, "tm", None) is not None and -50.0 < float(getattr(hd, "tm", None)) < 200.0 else None,
            "dg": _round((getattr(hd, "dg", None) or 0) / 1000, 2),
        },
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("backend.main:app", host="0.0.0.0", port=8000, reload=True)
