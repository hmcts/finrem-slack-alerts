import json
import azure.functions as func
import logging
from urllib.parse import quote
from dataclasses import dataclass
from datetime import datetime, timedelta
import base64
import gzip
from io import BytesIO
import requests
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient
from azure.monitor.query import LogsQueryClient, LogsQueryStatus

FINREM_CUI_ROLE_NAME = "finrem-citizen-ui"
FINREM_COS_ROLE_NAME = "finrem-case-orchestration-service"
FINREM_KNOWN_ROLE_NAMES = {FINREM_CUI_ROLE_NAME, FINREM_COS_ROLE_NAME}

OTHER_ROLE_NAME = "other"

SERVICE_DISPLAY_NAMES = {
    FINREM_CUI_ROLE_NAME: "CUI",
    FINREM_COS_ROLE_NAME: "COS",
    OTHER_ROLE_NAME: "Other",
}

key_vault_url = "https://finrem-slack-alerts.vault.azure.net/"

# Authenticates using azure
credential = DefaultAzureCredential()

# Create a SecretClient to interact with the Azure Key Vault
secret_client = SecretClient(vault_url=key_vault_url, credential=credential)

# Create a LogsQueryClient for Application Insights queries using Azure AD auth
logs_client = LogsQueryClient(credential)

# Get secrets from Azure Key Vault
try:
    workspace_id = secret_client.get_secret('app-insights-workspace-id').value
    slack_webhook_url = secret_client.get_secret('slack-webhook-url').value
    tenant_id = secret_client.get_secret('tenant-id').value
    resource_group_name = secret_client.get_secret('resource-group-name').value
    app_insights_resource_name = secret_client.get_secret('app-insights-resource-name').value
    subscription_id = secret_client.get_secret('subscription-id').value
except Exception as e:
    logging.error(f"Issue communicating with keyvault: {e}")
    exit(1)


# Define a dataclass to store the error logs
@dataclass
class ErrorLog:
    timestamp: str
    error_type: str
    error_message: str
    operation_id: str
    source_service: str
    azure_link: str

    def to_dict(self):
        return {
            "timestamp": self.timestamp,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "operation_id": self.operation_id,
            "source_service": self.source_service,
            "azure_link": self.azure_link
        }


# Function to query Application Insights using Azure AD authentication
def query_application_insights():
    query = """union(
    app('finrem-prod').exceptions
    | where timestamp > ago(5min)
    | where not (outerMessage has 'invalid csrf token' and operation_Name == 'POST /dynatraceSyntheticBeaconEndpoint')
    | project timestamp, errorType = type, errorMessage = outerMessage, operation_Id, sourceService = cloud_RoleName),
(
    app('finrem-prod').traces
    | where timestamp > ago(5min) and severityLevel == 3
    | where not (message has 'invalid csrf token' and operation_Name == 'POST /dynatraceSyntheticBeaconEndpoint')
    | project timestamp, errorType = message, errorMessage = message, operation_Id, sourceService = cloud_RoleName
)
| order by timestamp desc"""

    try:
        response = logs_client.query_workspace(
            workspace_id=workspace_id,
            query=query,
            timespan=timedelta(minutes=5)
        )

        if response.status == LogsQueryStatus.SUCCESS:
            # Convert the response to match the old format
            result = {
                'tables': [{
                    'rows': []
                }]
            }

            # Extract rows from the response
            if response.tables:
                table = response.tables[0]
                for row in table.rows:
                    result['tables'][0]['rows'].append(list(row))

            logging.info(result)
            return result
        else:
            logging.error(f"Query failed with status: {response.status}")
            return {'tables': [{'rows': []}]}
    except Exception as e:
        logging.error(f"Error querying Application Insights: {e}")
        return {'tables': [{'rows': []}]}


# Function to get the table rows from the raw JSON response
def get_rows_from_json(rows_as_json):
    list_of_rows = rows_as_json['tables'][0]['rows']
    error_logs = [ErrorLog(*row + ['']) for row in list_of_rows]
    return error_logs


def normalise_service_name(service_name):
    if service_name in FINREM_KNOWN_ROLE_NAMES:
        return service_name
    return OTHER_ROLE_NAME


# Function to get the unique operation IDs from the table rows (operations often raise several exceptions)
def unique_exceptions(all_exceptions):
    # Sort by timestamp to ensure we get the first exception for each operation
    all_exceptions.sort(key=lambda x: x.timestamp)
    unique_logs = []
    unique_operations_read = []

    # Get the first error-causing operation
    for log in all_exceptions:
        # logging.info(log.operation_id)
        if log.operation_id not in unique_operations_read:
            unique_operations_read.append(log.operation_id)
            unique_logs.append(log)

    # Add the Azure link to each unique error-causing operation
    for i in unique_logs:
        i.source_service = normalise_service_name(i.source_service)
        azure_link = generate_azure_link(tenant_id, subscription_id, app_insights_resource_name, 'microsoft.insights',
                                         app_insights_resource_name, i.operation_id)
        i.azure_link = azure_link
    return unique_logs


# Function to get the unique operation IDs from the table rows (operations often raise several exceptions)
def get_unique_operation_ids(list_of_errors):
    return list(set([row.operation_id for row in list_of_errors]))


def get_service_error_counts(rows):
    counts = {FINREM_CUI_ROLE_NAME: 0, FINREM_COS_ROLE_NAME: 0, OTHER_ROLE_NAME: 0}
    for row in rows:
        service = normalise_service_name(row.source_service)
        counts[service] += 1
    return counts


def get_service_unique_operation_counts(rows):
    service_operations = {FINREM_CUI_ROLE_NAME: set(), FINREM_COS_ROLE_NAME: set(), OTHER_ROLE_NAME: set()}
    for row in rows:
        service = normalise_service_name(row.source_service)
        service_operations[service].add(row.operation_id)
    return {service: len(operation_ids) for service, operation_ids in service_operations.items()}


# Function to perform further queries to get specific logs relating to a given operation ID
def parametrise_query(operation_id):
    return f'union traces, exceptions, requests | where operation_Id == "{operation_id}"'


# Extremely ugly function to generate the Azure link to the logs for a given operation ID
def generate_azure_link(tenant_id, subscription_id, resource_group, provider, component, operation_id):
    base_url = "https://portal.azure.com#@" + tenant_id
    resource_path = f"/subscriptions/{subscription_id}/resourceGroups/{resource_group}/providers/{provider}/components/{component}"
    compressed_query = compress_and_encode_query(parametrise_query(operation_id))

    # Calculate timespan for time surrounding the error
    end_time = datetime.utcnow().isoformat() + "Z"
    start_time = (datetime.utcnow() - timedelta(days=1)).isoformat() + "Z"
    timespan = f"{start_time}/{end_time}"

    return f"{base_url}/blade/Microsoft_OperationsManagementSuite_Workspace/Logs.ReactView/resourceId/{quote(resource_path, safe='')}/source/LogsBlade.AnalyticsShareLinkToQuery/q/{quote(compressed_query, safe='')}/timespan/{quote(timespan, safe='')}"


# Function to compress and encode the query string - needed for the Azure link
def compress_and_encode_query(query_str):
    compressed = BytesIO()
    with gzip.GzipFile(fileobj=compressed, mode='wb') as f:
        f.write(query_str.encode('utf-8'))
    return base64.b64encode(compressed.getvalue()).decode('utf-8')


# Function to generate the Slack message
def build_service_section(service_name, error_blocks):
    if not error_blocks:
        return []

    display_name = SERVICE_DISPLAY_NAMES.get(service_name, service_name)

    blocks = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*{display_name} exceptions*"
            }
        },
        {
            "type": "section",
            "fields": [
                {"type": "mrkdwn", "text": "*Initial Exception Type*"},
                {"type": "mrkdwn", "text": "*Operation*"}
            ]
        }
    ]
    blocks.extend(error_blocks)
    blocks.append({"type": "divider"})
    return blocks


def generate_message(cui_errors, cos_errors, other_errors, service_error_counts, service_operation_counts):
    error_count_lines = [
        f"CUI: {service_error_counts[FINREM_CUI_ROLE_NAME]}",
        f"COS: {service_error_counts[FINREM_COS_ROLE_NAME]}"
    ]
    if service_error_counts[OTHER_ROLE_NAME] != 0:
        error_count_lines.append(f"Other: {service_error_counts[OTHER_ROLE_NAME]}")

    operation_count_lines = [
        f"CUI: {service_operation_counts[FINREM_CUI_ROLE_NAME]}",
        f"COS: {service_operation_counts[FINREM_COS_ROLE_NAME]}"
    ]
    if service_operation_counts[OTHER_ROLE_NAME] != 0:
        operation_count_lines.append(f"Other: {service_operation_counts[OTHER_ROLE_NAME]}")

    blocks = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": "New Exception Alert"
            }
        },
        {
            "type": "divider"
        },
        {
            "type": "section",
            "fields": [
                {
                    "type": "mrkdwn",
                    "text": "*Number of errors*\n" + "\n".join(error_count_lines)
                },
                {
                    "type": "mrkdwn",
                    "text": "*Number of unique operations*\n" + "\n".join(operation_count_lines)
                }
            ]
        },
        {
            "type": "divider"
        }
    ]
    blocks.extend(build_service_section(FINREM_CUI_ROLE_NAME, cui_errors))
    blocks.extend(build_service_section(FINREM_COS_ROLE_NAME, cos_errors))
    blocks.extend(build_service_section(OTHER_ROLE_NAME, other_errors))
    message = {"blocks": blocks}

    return message


# Function to build the Slack table of errors
def build_error_table(rows):
    output = []
    for i, j in enumerate(rows):
        output.append({"type": "section",
                       "fields": [{"type": "mrkdwn", "text": f'{j.error_type}'},
                                  {"type": "mrkdwn", "text": f'<{j.azure_link}|{j.operation_id}>'}]
                       })
    return output


def group_errors_by_service(rows):
    grouped_errors = {FINREM_CUI_ROLE_NAME: [], FINREM_COS_ROLE_NAME: [], OTHER_ROLE_NAME: []}
    for row in rows:
        service = normalise_service_name(row.source_service)
        row.source_service = service
        grouped_errors[service].append(row)
    return grouped_errors


app = func.FunctionApp()


@app.function_name(name="AzureTimerTrigger")
@app.schedule(schedule="0 */5 * * * *", arg_name="AzureTimerTrigger", run_on_startup=False)
def trigger_function(AzureTimerTrigger: func.TimerRequest) -> None:
    logging.info("Starting...")
    query_data = query_application_insights()
    rows = get_rows_from_json(query_data)
    operation_ids = get_unique_operation_ids(rows)
    num_operation_ids = len(operation_ids)
    logging.info(f"{num_operation_ids} events found")
    if num_operation_ids == 0:
        return
    
    all_classes = unique_exceptions(rows)
    service_error_counts = get_service_error_counts(rows)
    service_operation_counts = get_service_unique_operation_counts(rows)

    grouped_errors = group_errors_by_service(all_classes)
    cui_error_data = build_error_table(grouped_errors[FINREM_CUI_ROLE_NAME])
    cos_error_data = build_error_table(grouped_errors[FINREM_COS_ROLE_NAME])
    other_error_data = build_error_table(grouped_errors[OTHER_ROLE_NAME])

    built_message = generate_message(
        cui_error_data,
        cos_error_data,
        other_error_data,
        service_error_counts,
        service_operation_counts
    )

    response_from_slack = requests.post(slack_webhook_url, json=built_message)
    if response_from_slack.raise_for_status() is not None:
        logging.error(response_from_slack.raise_for_status())
    logging.info(func.HttpResponse(f"{response_from_slack.status_code}, {response_from_slack.text}"))
    
    return
