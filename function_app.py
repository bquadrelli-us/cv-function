import azure.functions as func
import logging
import json
import os
import requests
import base64
import typing

app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)

# Mismo secreto que configuraste al crear la suscripción
CLIENT_STATE = "mi-secreto-super-seguro"
base_url = "https://graph.microsoft.com/v1.0/"

def get_access_token():
    """
    Canjea el Refresh Token guardado por un nuevo Access Token temporal.
    """
    tenant_id = os.environ.get("TENANT_ID")
    token_url = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
    
    payload = {
        'client_id': os.environ.get("CLIENT_ID"),
        'client_secret': os.environ.get("CLIENT_SECRET"),
        'refresh_token': os.environ.get("REFRESH_TOKEN"),
        'grant_type': 'refresh_token',
        'scope': 'https://graph.microsoft.com/Mail.Read'
    }

    try:
        response = requests.post(token_url, data=payload)
        response.raise_for_status()
        return response.json().get("access_token")
    except Exception as e:
        logging.error(f"Error obteniendo Access Token: {str(e)}")
        return None

def get_email_content(resource_url, access_token):
    """
    Usa el token para descargar el correo desde Graph API.
    """
    
    # A veces el resource viene con la barra inicial, a veces no. Aseguramos formato.
    if resource_url.startswith("/"):
        resource_url = resource_url[1:]
        
    full_url = base_url + resource_url

    headers = {
        'Authorization': f'Bearer {access_token}',
        'Content-Type': 'application/json'
    }

    try:
        response = requests.get(full_url, headers=headers)
        response.raise_for_status()
        return response.json()
    except Exception as e:
        logging.error(f"Error leyendo el mail: {str(e)}")
        return None

def get_attachments(resource_url, access_token):
    """
    Descarga los adjuntos del mensaje desde Graph API.
    """
    
    if resource_url.startswith("/"):
        resource_url = resource_url[1:]
    
    full_url = base_url + resource_url + "/attachments"

    headers = {
        'Authorization': f'Bearer {access_token}',
        'Content-Type': 'application/json'
    }

    try:
        response = requests.get(full_url, headers=headers)
        response.raise_for_status()
        return response.json().get("value", [])
    except Exception as e:
        logging.error(f"Error obteniendo adjuntos: {str(e)}")
        return []

@app.route(
    route="cvanalyzer",
    methods=["GET", "POST"],
    auth_level=func.AuthLevel.ANONYMOUS
)
@app.queue_output(arg_name="msg", queue_name="email-processing-queue", connection="AzureWebJobsStorage")
def cvanalyzer(req: func.HttpRequest, msg: func.Out[typing.List[str]]) -> func.HttpResponse:
    logging.info("Webhook Outlook recibido")

    # 1. Validación de suscripción (Handshake)
    validation_token = req.params.get("validationToken")
    if validation_token:
        logging.info("Validando nueva suscripción...")
        return func.HttpResponse(
            validation_token,
            status_code=200,
            mimetype="text/plain"
        )

    # 2. Procesar notificaciones
    try:
        data = req.get_json()
    except ValueError:
        return func.HttpResponse("Invalid JSON", status_code=400)

    messages_to_queue = []
    
    for notification in data.get("value", []):
        # Validar Client State para seguridad
        if notification.get("clientState") != CLIENT_STATE:
            logging.warning("Intento de spoofing: clientState inválido")
            continue
            
        # Solo nos interesan creaciones
        change_type = notification.get("changeType")
        if change_type == "created":
            messages_to_queue.append(json.dumps(notification))

    if messages_to_queue:
        logging.info(f"Encolando {len(messages_to_queue)} notificaciones para procesamiento asíncrono.")
        msg.set(messages_to_queue)

    # Respondemos SIEMPRE rápido para que Graph no reintente
    return func.HttpResponse("Accepted", status_code=202)

@app.queue_trigger(arg_name="msg", queue_name="email-processing-queue", connection="AzureWebJobsStorage")
def process_email_queue(msg: func.QueueMessage):
    try:
        body = msg.get_body().decode('utf-8')
        notification = json.loads(body)
    except Exception as e:
        logging.error(f"Error parseando mensaje de cola: {e}")
        return

    resource_id = notification.get("resource")
    logging.info(f"Procesando recurso desde cola: {resource_id}")

    access_token = get_access_token()
    if not access_token:
        logging.error("No se pudo obtener Access Token. Reintentando más tarde (la excepción devolverá el mensaje a la cola).")
        raise Exception("Error de autenticación - Access Token nulo")

    email_data = get_email_content(resource_id, access_token)
    
    if email_data:
        asunto = email_data.get("subject", "Sin asunto")
        remitente = email_data.get("from", {}).get("emailAddress", {}).get("address")
        
        body_content = asunto + "\n\n" + email_data.get("bodyPreview")
        logging.info(f"Cuerpo: {body_content}")
        logging.info(f"CORREO PROCESADO: De: {remitente} | Asunto: {asunto}")
        
        adjuntos = get_attachments(resource_id, access_token)
        logging.info(f"Se encontraron {len(adjuntos)} adjuntos.")

        for adj in adjuntos:
            nombre = adj.get("name")
            tamano = adj.get("size")
            
            logging.info(f"   - Adjunto: {nombre} ({tamano} bytes)")
            
            content_b64 = adj.get("contentBytes")
            if content_b64:
                try:
                    file_content = base64.b64decode(content_b64)
                    
                    backend_url = os.environ.get("BACKEND_URL") + "/api/analyze/single"
                    position_description = body_content
                    
                    files = {'cvFiles': (nombre, file_content)}
                    payload = {'positionApplied': position_description}
                    
                    logging.info(f"Enviando {nombre} a analizar...")
                    # Timeout explícito para evitar bloqueos largos
                    resp = requests.post(backend_url, files=files, data=payload, timeout=60)
                    resp.raise_for_status()
                    logging.info(f"Análisis enviado correctamente: {resp.status_code}")

                except Exception as e:
                    logging.error(f"Error procesando adjunto {nombre}: {str(e)}")
                    # Opcional: Si falla un adjunto vital, podríamos hacer raise para reintentar todo el mensaje
