import json
import requests
from pathlib import Path

API_URL = "https://signcollect.nl/blendBaking/api.php"
JOBS_API_URL = "https://signcollect.nl/blendBaking/jobs.php"


class BlendJobsClient:
    def __init__(self, credentials_path: str | Path = "blend-jobs.local.json"):
        creds = json.loads(Path(credentials_path).read_text(encoding="utf-8"))
        self.session = requests.Session()
        login = self.session.post(
            JOBS_API_URL, params={"action": "login"}, json=creds, timeout=15
        )
        login.raise_for_status()
        self.write_headers = {"X-CSRF-Token": login.json()["csrfToken"]}

    def call(
        self,
        method: str,
        resource: str,
        *,
        row_id: int | None = None,
        body: dict | None = None,
        **filters,
    ):
        params = {"resource": resource, **filters}
        if row_id is not None:
            params["id"] = row_id
        response = self.session.request(
            method,
            JOBS_API_URL,
            params=params,
            json=body,
            headers=self.write_headers if method != "GET" else {},
            timeout=15,
        )
        response.raise_for_status()
        return None if response.status_code == 204 else response.json()

    def get_all_jobs_map(self) -> dict[int, dict]:
        """Fetches all existing jobs from the DB keyed by sourceViconFileId."""
        jobs_by_vicon_id: dict[int, dict] = {}
        after_id = None
        while True:
            filters = {"limit": 200}
            if after_id is not None:
                filters["afterId"] = after_id
            page = self.call("GET", "jobs", **filters)
            for item in page.get("items", []):
                jobs_by_vicon_id[int(item["sourceViconFileId"])] = item
            after_id = page.get("nextAfterId")
            if after_id is None:
                break
        return jobs_by_vicon_id
    
    def upload_take(
        self,
        take_id: int,
        fbx_path: str | Path,
        gloss_srt_path: str | Path,
        gvg_srt_path: str | Path,
        blend_method: str = "CrossBlending",
    ) -> dict:
        with (
            open(fbx_path, "rb") as fbx,
            open(gloss_srt_path, "rb") as gloss,
            open(gvg_srt_path, "rb") as gvg,
        ):
            response = self.session.post(
                JOBS_API_URL,
                params={"resource": "takeUpload", "id": take_id},
                headers=self.write_headers,
                data={"blendMethod": blend_method},
                files={
                    "fbx": fbx,
                    "glossSrt": gloss,
                    "gvgSrt": gvg,
                },
                timeout=120,
            )
        response.raise_for_status()
        return response.json()


_client: BlendJobsClient | None = None


def get_db_client(credentials_path: str | Path = "blend-jobs.local.json") -> BlendJobsClient:
    global _client
    if _client is None:
        _client = BlendJobsClient(credentials_path)
    return _client


def _sync_job_to_db(
    client: BlendJobsClient,
    base_id: str,
    job: dict,
    status_changed: bool,
    input_changed: bool,
    substitutions_changed: bool,
) -> int:
    source_vicon_id = job.get("source_vicon_id")
    if source_vicon_id is None:
        timings_data = requests.get(API_URL, params={"action": "timings", "base": base_id}).json()
        source_vicon_id = int(timings_data["sentences"][0]["sourceViconFileId"])
        job["source_vicon_id"] = source_vicon_id
        
    db_job_id = job.get("db_job_id")

    # 1. Resolve or create the Job row in the DB
    if db_job_id is None:
        existing = client.call("GET", "jobs", sourceViconFileId=source_vicon_id)
        if existing["items"]:
            db_job_id = existing["items"][0]["id"]
        else:
            created = client.call(
                "POST",
                "jobs",
                body={
                    "sourceViconFileId": source_vicon_id,
                    "llmInput": job["input"],
                    "status": job["status"],
                },
            )
            return created["id"]

    # 2. Patch Job fields if status or input changed
    patch_body = {}
    if status_changed:
        patch_body["status"] = job["status"]
    if input_changed:
        patch_body["llmInput"] = job["input"]
    if patch_body:
        client.call("PATCH", "jobs", row_id=db_job_id, body=patch_body)
        print(f"Updated job {db_job_id} in DB with changes: {patch_body}")

    # 3. Create Substitutions & Takes when substitutions are saved
    if substitutions_changed and job.get("substitutions"):
        # Avoid duplicating substitutions if re-run on the same job
        existing_subs = client.call("GET", "substitutions", jobId=db_job_id)["items"]
        sub_id_by_index = {int(s["glossIndex"]): s["id"] for s in existing_subs}

        # Group LLM variations by zero-based glossIndex
        # NOTE: Adjust dict keys below if your LLM JSON uses camelCase (e.g., glossIndex)
        by_index: dict[int, list[dict]] = {}
        for sub in job["substitutions"]:
            idx = int(sub["index"])
            by_index.setdefault(idx, []).append(sub)

        for gloss_index, variations in by_index.items():
            sub_id = sub_id_by_index.get(gloss_index)
            if sub_id is None:
                created_sub = client.call(
                    "POST",
                    "substitutions",
                    body={"jobId": db_job_id, "glossIndex": gloss_index},
                )
                sub_id = created_sub["id"]

            for var in variations:
                created_take = client.call(
                    "POST",
                    "takes",
                    body={
                        "substitutionId": sub_id,
                        "replacementGloss": var["label"],
                        "resultingSentence": var["zin"],
                        "donorViconFileId": var.get("donor_vicon_file_id"),
                        "donorCueIndex": var.get("donor_cue_index"),
                        "blendMethod": var.get("blend_method"),
                        "status": var.get("status", "PENDING"),
                    }
                )
                var["db_take_id"] = created_take["id"]
            print(f"Posted {len(variations)} takes for substitution {sub_id} (glossIndex {gloss_index}) in job {db_job_id}")

    return db_job_id


def update_job(
    tracker_path: str | Path,
    base_id: str,
    status_update: str,
    input_data: dict = None,
    substitutions: list = None,
    sync_db: bool = True,
) -> None:
    """
    Safely updates a specific job entry in job_tracker.json and mirrors changes to the DB.
    """
    tracker_path = Path(tracker_path).resolve()
    tracker_path.parent.mkdir(parents=True, exist_ok=True)

    data = {}
    if tracker_path.is_file():
        with open(tracker_path, "r", encoding="utf-8") as f:
            try:
                data = json.load(f)
            except json.JSONDecodeError:
                data = {}

    if base_id not in data:
        data[base_id] = {
            "status": "PENDING",
            "input": {
                "nederlands_zin": "",
                "original_glosses": [],
                "gvg_zin": [],
            },
            "substitutions": [],
        }

    job = data[base_id]

    if status_update:
        job["status"] = status_update

    if input_data:
        job["input"].update(input_data)

    if substitutions is not None:
        job["substitutions"] = substitutions

    if sync_db:
        client = get_db_client()
        db_job_id = _sync_job_to_db(
            client=client,
            base_id=base_id,
            job=job,
            status_changed=bool(status_update),
            input_changed=bool(input_data),
            substitutions_changed=substitutions is not None,
        )
        job["db_job_id"] = db_job_id

    with open(tracker_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=4)
        
def upload_take(
    tracker_path: str | Path,
    base_id: str,
    gloss_index: int,
    label: str,
    *,
    donor_vicon_file_id: int | None = None,
    donor_cue_index: int | None = None,
    blend_method: str | None = None,
    status_update: str | None = None,
    fbx_path: str | Path | None = None,
    gloss_srt_path: str | Path | None = None,
    gvg_srt_path: str | Path | None = None,
    sync_db: bool = True,
) -> dict | None:
    """
    Updates a single take (substitution variation) in job_tracker.json and the DB:
    - Patches donor info, blendMethod, and/or status on the 'takes' resource.
    - Uploads FBX + gloss SRT + GVG SRT via 'takeUpload' if file paths are provided.
    """
    tracker_path = Path(tracker_path).resolve()
    data = json.loads(tracker_path.read_text(encoding="utf-8"))

    job = data.get(base_id)
    if not job:
        raise KeyError(f"Base ID '{base_id}' not found in {tracker_path}")

    # Find the matching substitution variation in job_tracker.json
    target_sub = next(
        (
            sub for sub in job.get("substitutions", [])
            if int(sub.get("index", -1)) == int(gloss_index) and sub.get("label") == label
        ),
        None,
    )
    if target_sub is None:
        raise KeyError(f"Take '{label}' at index {gloss_index} not found under '{base_id}'")

    # Update local fields
    patch_body: dict = {}
    if donor_vicon_file_id is not None:
        target_sub["donor_vicon_file_id"] = int(donor_vicon_file_id)
        patch_body["donorViconFileId"] = int(donor_vicon_file_id)

    if donor_cue_index is not None:
        target_sub["donor_cue_index"] = int(donor_cue_index)
        patch_body["donorCueIndex"] = int(donor_cue_index)

    if blend_method is not None:
        target_sub["blend_method"] = blend_method
        patch_body["blendMethod"] = blend_method

    if status_update is not None:
        target_sub["status"] = status_update
        patch_body["status"] = status_update

    upload_result = None
    if sync_db:
        client = get_db_client()
        take_id = target_sub.get("db_take_id")
        if take_id is None:
            raise ValueError(f"No db_take_id stored for '{base_id}' -> '{label}' (index {gloss_index})")

        # 1. Patch take metadata (donor info, blendMethod, status)
        if patch_body:
            client.call("PATCH", "takes", row_id=take_id, body=patch_body)

        # 2. Upload files if all three paths are provided
        if fbx_path and gloss_srt_path and gvg_srt_path:
            upload_result = client.upload_take(
                take_id=take_id,
                fbx_path=fbx_path,
                gloss_srt_path=gloss_srt_path,
                gvg_srt_path=gvg_srt_path,
                blend_method=blend_method or target_sub.get("blend_method") or "CrossBlending",
            )
            target_sub["uploaded"] = True
            target_sub["server_paths"] = upload_result
            # Ensure status is DONE in local tracker if takeUpload marks it DONE on the server
            if status_update is None and isinstance(upload_result, dict) and upload_result.get("status"):
                target_sub["status"] = upload_result["status"]

    tracker_path.write_text(json.dumps(data, ensure_ascii=False, indent=4), encoding="utf-8")
    return upload_result
 


def populate_job_tracker(filename: str | Path, sync_db: bool = True) -> Path:
    """
    Fetches available bases from the API and populates job_tracker.json and the DB
    without touching existing entries.
    """
    filepath = Path(filename).resolve()

    params = {"action": "bases"}
    response = requests.get(API_URL, params=params)
    response.raise_for_status()
    api_data = response.json()

    if isinstance(api_data, dict) and not api_data.get("success", True):
        raise ValueError(f"API Error: {api_data.get('error', 'Unknown error')}")

    bases = api_data.get("bases", {})

    if not filepath.is_file() or filepath.stat().st_size == 0:
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump({}, f, ensure_ascii=False, indent=4)

    with open(filepath, "r", encoding="utf-8") as f:
        tracker_data = json.load(f)

    existing_db_jobs = {}
    client = None
    if sync_db:
        client = get_db_client()
        existing_db_jobs = client.get_all_jobs_map()

    new_entries = 0
    for base_id in bases:
        timings_data = requests.get(API_URL, params={"action": "timings", "base": base_id}).json()
        source_vicon_id = timings_data["sentences"][0]["sourceViconFileId"]
        
        if source_vicon_id is None:
            print(f"Warning: No sourceViconFileId found for base_id {base_id}. Skipping.")
            continue
            
        source_vicon_id = int(source_vicon_id)
        
        if base_id not in tracker_data:
            tracker_data[base_id] = {
                "source_vicon_id": source_vicon_id,
                "status": "PENDING",
                "input": {
                    "nederlands_zin": "",
                    "original_glosses": [],
                    "gvg_zin": [],
                },
                "substitutions": [],
            }
        else:
            tracker_data[base_id]["source_vicon_id"] = source_vicon_id

        if sync_db and client is not None:
            if source_vicon_id in existing_db_jobs:
                tracker_data[base_id]["db_job_id"] = existing_db_jobs[source_vicon_id]["id"]
                # Dont do anything for now
                # client.call(
                #     "PATCH",
                #     "jobs",
                #     row_id=existing_db_jobs[source_vicon_id]["id"],
                #     body={"llmInput": None},
                # )
            else:
                # Create a new job in the DB if it doesn't exist
                created = client.call(
                    "POST",
                    "jobs",
                    body={
                        "sourceViconFileId": source_vicon_id,
                        "llmInput": None,
                        "status": "PENDING",
                    },
                )
                tracker_data[base_id]["db_job_id"] = created["id"]
                new_entries += 1
                print(f"Created new job in DB for base_id {base_id} with sourceViconFileId {source_vicon_id}.")
                
    print(f"Added {new_entries} new entries to the DB.")
    
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(tracker_data, f, ensure_ascii=False, indent=4)

    print(f"Successfully populated job tracker at '{filepath}'")
    return filepath
