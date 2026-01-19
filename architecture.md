# Arquitectura de Procesamiento de Correos Asíncrono

Este documento describe la arquitectura implementada para manejar notificaciones webhooks de Microsoft Graph (Outlook) de manera robusta y escalable, utilizando el patrón **Queue-Based Load Leveling** en Azure Functions.

## Diagrama de Flujo

El siguiente diagrama ilustra cómo fluyen los datos desde la recepción del correo hasta el envío al backend de análisis.

```mermaid
sequenceDiagram
    participant MG as Microsoft Graph
    participant F_HTTP as Azure Function<br/>(HTTP Trigger: cvanalyzer)
    participant Queue as Azure Storage Queue<br/>(email-processing-queue)
    participant F_Queue as Azure Function<br/>(Queue Trigger: process_email_queue)
    participant Backend as Backend API<br/>(CV Analyzer)

    Note over MG, F_HTTP: Fase 1: Ingesta Rápida (Síncrona)
    MG->>F_HTTP: POST /api/cvanalyzer (Webhook Notification)
    activate F_HTTP
    F_HTTP->>F_HTTP: Deserializar JSON
    F_HTTP->>F_HTTP: Validar clientState (Seguridad)
    F_HTTP->>Queue: Encolar mensaje (JSON Notification)
    F_HTTP-->>MG: 202 Accepted (Inmediato < 1s)
    deactivate F_HTTP
    
    Note right of F_HTTP: Graph no reintenta ni hace timeout.

    Note over Queue, Backend: Fase 2: Procesamiento (Asíncrono)
    Queue->>F_Queue: Trigger (Nuevo mensaje disponible)
    activate F_Queue
    F_Queue->>MG: GET /users/{id}/messages/{id} (Obtener Email)
    MG-->>F_Queue: JSON Email Content
    F_Queue->>MG: GET /users/{id}/messages/{id}/attachments
    MG-->>F_Queue: Attachments List
    
    loop Por cada adjunto PDF/DOCX
        F_Queue->>Backend: POST /api/analyze/single
        Backend-->>F_Queue: 200 OK
    end

    alt Éxito
        F_Queue->>Queue: Borrar mensaje (Commit)
    else Error (Excepción)
        F_Queue->>Queue: Devolver mensaje (Reintento automático)
        Note left of Queue: Reintenta hasta 5 veces,<br/>luego va a Poison Queue.
    end
    deactivate F_Queue
```

## Componentes

### 1. Ingesta (Webhook Receiver)
*   **Función:** `cvanalyzer` (HTTP Trigger)
*   **Responsabilidad:** "Portero". Su único trabajo es recibir la notificación, validar que sea legítima y guardarla de forma segura.
*   **Objetivo de Diseño:** Velocidad extrema. Debe responder antes de 3 segundos para satisfacer el SLA de Microsoft Graph y evitar reintentos innecesarios.
*   **Salida:** Un mensaje JSON en la cola `email-processing-queue`.

### 2. Almacenamiento Intermedio (Broker)
*   **Recurso:** Azure Storage Queue (`email-processing-queue`)
*   **Responsabilidad:** "buffer" persistente. Garantiza que ninguna notificación se pierda, incluso si el sistema de procesamiento está saturado o caído temporalmente. Si la función de procesamiento falla, la cola retiene el mensaje para reintentarlo.

### 3. Procesamiento (Worker)
*   **Función:** `process_email_queue` (Queue Trigger)
*   **Responsabilidad:** "Trabajador pesado". Realiza las tareas lentas:
    *   Negociación de tokens OAuth.
    *   Descarga de contenido y archivos grandes desde Graph API.
    *   Envío de datos al Backend.
*   **Escalabilidad:** Azure escala automáticamente el número de instancias de esta función basándose en cuántos mensajes hay en la cola.

## Ventajas de esta Arquitectura

1.  **Prevención de Timeouts:** Desacopla la latencia de Microsoft Graph de la latencia de tu Backend.
2.  **Resiliencia:** Si el Backend está caído, los mensajes se quedan en la cola y se procesan cuando vuelve a estar online.
3.  **Manejo de Errores:** Reintentos automáticos (exponential backoff) para fallos transitorios de red.
