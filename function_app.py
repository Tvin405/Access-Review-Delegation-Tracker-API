import functools
import json
import logging
import os
import uuid
from datetime import date, datetime, timezone

import azure.functions as func
from azure.core.credentials import AzureNamedKeyCredential
from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from azure.data.tables import TableServiceClient, UpdateMode
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient


app = func.FunctionApp()

_conn = os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING")
logging.warning("TelemetrySetup: connection string present = %s", bool(_conn))
if _conn:
    try:
        from azure.monitor.opentelemetry import configure_azure_monitor
        configure_azure_monitor(enable_live_metrics=True)
        logging.warning("TelemetrySetup: Azure Monitor configured")
    except Exception:
        logging.exception("TelemetrySetup: Azure Monitor failed to start")

#############################################TABLE CLIENT#####################################################

TABLE_NAME = os.environ.get("TABLE_NAME", "accessreviews")
PARTITION_KEY = "accessreviews"
_table_client = None

def table():
    global _table_client
    if _table_client is None:
        endpoint = os.environ.get("STORAGE_TABLE_ENDPOINT")
        if "127.0.0.1" in endpoint:
            # Use Azurite emulator credentials when running locally
            credential = AzureNamedKeyCredential("devstoreaccount1", os.environ["AZURITE_ACCOUNT_KEY"])
        else:
            # Use Azure credentials (managed identity) in production
            credential = DefaultAzureCredential()
        service = TableServiceClient(endpoint=endpoint, credential=credential)
        _table_client = service.create_table_if_not_exists(TABLE_NAME)
    return _table_client

def to_record(entity):
    record = {k: v for k, v in entity.items() if k not in ("PartitionKey", "RowKey")}
    record["id"] = entity["RowKey"]
    return record

def all_access_reviews():
    entities = table().query_entities(f"PartitionKey eq '{PARTITION_KEY}'")
    return [to_record(e) for e in entities]

def check_flat(body):
    for key, value in body.items():
        if isinstance(value, (dict, list)):
            raise ValueError(f"'{key}' must be a string, number, or boolean, not a nested object or array")

##########################################FIELD VALIDATION#####################################################

ALLOWED_ACCESS_TYPES = {"PIM", "PAM", "PAW", "Standard"}
ALLOWED_STATUSES = {"active", "revoked", "expired"}
REQUIRED_FIELDS = ("user", "role", "accessType", "status", "startDate", "expirationDate")

def validate_fields(body):
    missing = [f for f in REQUIRED_FIELDS if not str(body.get(f, "")).strip()]
    if missing:
        raise ValueError(f"Missing required fields: {', '.join(missing)}")
    if body["accessType"] not in ALLOWED_ACCESS_TYPES:
        raise ValueError("accessType must be one of: PIM, PAM, PAW, Standard")
    if body["status"] not in ALLOWED_STATUSES:
        raise ValueError("status must be one of: active, revoked, expired")
    try:
        start = date.fromisoformat(str(body["startDate"]))
        end = date.fromisoformat(str(body["expirationDate"]))
    except ValueError:
        raise ValueError("startDate and expirationDate must be dates in YYYY-MM-DD format")
    if end < start:
        raise ValueError("expirationDate must be on or after startDate")
    
############################################ERROR HANDLING#####################################################

class AuthError(Exception):
    pass
class NotFoundError(Exception):
    pass
class ConflictError(Exception):
    pass
def handle_exceptions(handler):
    @functools.wraps(handler)
    def wrapper(*args, **kwargs):
        try:
            return handler(*args, **kwargs)
        except AuthError as exc:
            return func.HttpResponse(
                json.dumps({"error": str(exc)}),
                status_code=401,
                mimetype="application/json"
            )
        except NotFoundError as exc:
            return func.HttpResponse(
                json.dumps({"error": str(exc)}),
                status_code=404,
                mimetype="application/json"
            )
        except ConflictError as exc:
            return func.HttpResponse(
                json.dumps({"error": str(exc)}),
                status_code=409,
                mimetype="application/json"
            )
        except ValueError as exc:
            return func.HttpResponse(
                json.dumps({"error": str(exc)}),
                status_code=400,
                mimetype="application/json"
            )
        except Exception:
            logging.exception("Unhandled API exception")
            return func.HttpResponse(
                json.dumps({"error": "Internal Server Error"}),
                status_code=500,
                mimetype="application/json"
            )
    return wrapper

############################################AUTHENTICATION#####################################################

def getToken(secret_name="api-key"):
    credential = DefaultAzureCredential()
    client = SecretClient(vault_url=os.environ.get("KEY_VAULT_URL"), credential=credential)
    token = client.get_secret(secret_name)
    return token

def validateToken(request: func.HttpRequest):
    token = getToken("api-key")
    if not token.value or request.headers.get("x-api-key") != token.value:
        raise AuthError("Unauthorized: Invalid or missing API key")

def validateAdminToken(request: func.HttpRequest):
    admin_token = getToken("admin-key")
    if not admin_token.value or request.headers.get("x-admin-key") != admin_token.value:
        raise AuthError("Unauthorized: Admin key required for purge")

def find_access_review(request: func.HttpRequest):
    group_id = request.route_params.get("id")
    try:
        table().get_entity(partition_key=PARTITION_KEY, row_key=group_id)
    except ResourceNotFoundError:
        raise NotFoundError(f"Access review with ID {group_id} not found")
    return group_id

###########################################API ENDPOINTS#####################################################

@app.route(route="access-reviews", methods=["GET"], auth_level = func.AuthLevel.ANONYMOUS)
@handle_exceptions
def get_access_reviews(req: func.HttpRequest) -> func.HttpResponse:
    validateToken(req)
    return func.HttpResponse(
        json.dumps(all_access_reviews()),
        status_code=200,
        mimetype="application/json",
    )

@app.route(route="access-reviews", methods=["POST"], auth_level = func.AuthLevel.ANONYMOUS)
@handle_exceptions
def create_access_review(req: func.HttpRequest) -> func.HttpResponse:
    validateToken(req)
    body = req.get_json()
    if not isinstance(body, dict):
        raise ValueError("Request body must be a JSON object")
    check_flat(body)
    validate_fields(body)
    group_id = str(uuid.uuid4())
    body["id"] = group_id
    try:
        table().create_entity({"PartitionKey": PARTITION_KEY, "RowKey": group_id, **body})
    except ResourceExistsError:
        raise ConflictError("Item already exists.")
    return func.HttpResponse(
        json.dumps(body),
        status_code=201,
        mimetype="application/json"
    )

@app.route(route="access-reviews/{id}", methods=["PUT"], auth_level = func.AuthLevel.ANONYMOUS)
@handle_exceptions
def update_access_review(req: func.HttpRequest) -> func.HttpResponse:
    validateToken(req)
    group_id = find_access_review(req)
    body = req.get_json()
    if not isinstance(body, dict):
        raise ValueError("Request body must be a JSON object")
    check_flat(body)
    validate_fields(body)
    body["id"] = group_id
    table().upsert_entity(
        {"PartitionKey": PARTITION_KEY, "RowKey": group_id, **body},
        mode=UpdateMode.REPLACE,
    )
    return func.HttpResponse(
        json.dumps(body),
        status_code=200,
        mimetype="application/json"
    )

@app.route(route="access-reviews/{id}", methods=["DELETE"], auth_level = func.AuthLevel.ANONYMOUS)
@handle_exceptions
def delete_access_review(req: func.HttpRequest) -> func.HttpResponse:
    validateToken(req)
    group_id = find_access_review(req)
    table().delete_entity(partition_key=PARTITION_KEY, row_key=group_id)
    return func.HttpResponse(
        json.dumps({"message": f"Access review with ID {group_id} deleted"}),
        status_code=200,
        mimetype="application/json"
    )

##########################################EXTRA#####################################################

@app.route(route="access-reviews", methods=["DELETE"], auth_level = func.AuthLevel.ANONYMOUS)
@handle_exceptions
def purge_access_review(req: func.HttpRequest) -> func.HttpResponse:
    validateToken(req)
    validateAdminToken(req)
    reviews = all_access_reviews()
    for review in reviews:
        table().delete_entity(partition_key=PARTITION_KEY, row_key=review["id"])
    deleted = len(reviews)
    return func.HttpResponse(
        json.dumps({"message": f"All access reviews deleted. Total deleted: {deleted}"}),
        status_code=200,
        mimetype="application/json"
    )

@app.route(route="access-reviews/count", methods=["GET"], auth_level = func.AuthLevel.ANONYMOUS)
@handle_exceptions
def count_access_review(req: func.HttpRequest) -> func.HttpResponse:
    validateToken(req)
    return func.HttpResponse(
        json.dumps({"count": len(all_access_reviews())}),
        status_code=200,
        mimetype="application/json"
    )

@app.route(route="access-reviews/{id}", methods=["GET"], auth_level = func.AuthLevel.ANONYMOUS)
@handle_exceptions
def get_access_review(req: func.HttpRequest) -> func.HttpResponse:
    validateToken(req)
    group_id = find_access_review(req)
    entity = table().get_entity(partition_key=PARTITION_KEY, row_key=group_id)
    return func.HttpResponse(
        json.dumps(to_record(entity)),
        status_code=200,
        mimetype="application/json"
    )

##########################################BATCH VALIDATION#####################################################

@app.route(route="access-reviews/validate", methods=["PATCH"], auth_level = func.AuthLevel.ANONYMOUS)
@handle_exceptions
def validate_access_reviews(req: func.HttpRequest) -> func.HttpResponse:
    validateToken(req)
    now = datetime.now(timezone.utc)
    today = now.date().isoformat()
    updated = 0
    for review in all_access_reviews():
        expiration = str(review.get("expirationDate") or "9999-12-31")
        if review.get("status") == "active" and expiration < today:
            table().update_entity(
                {
                    "PartitionKey": PARTITION_KEY,
                    "RowKey": review["id"],
                    "status": "expired",
                    "needsRevocation": True,
                    "validatedOn": now.isoformat(timespec="seconds"),
                },
                mode=UpdateMode.MERGE,
            )
            updated += 1    
    logging.info("ValidationCompleted", extra={"microsoft.custom_event.name": "ValidationCompleted", "updatedCount": updated})
    return func.HttpResponse(
        json.dumps({"updatedCount": updated, "timestamp": now.isoformat(timespec="seconds")}),
        status_code=200,
        mimetype="application/json"
    )