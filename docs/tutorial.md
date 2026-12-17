## Use the Policy Detection Service with Swagger UI

Swagger UI provides an interactive web interface for using the Policy Detection and Classification Service. You can submit text or a web page URL and inspect the detected policy terms directly in your browser.

**1. Start the service**

Open PowerShell in the project root directory.

Create and activate a virtual environment:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

Install the project and its dependencies:

```powershell
python -m pip install .
```

Start the application using the Python file containing the Connexion application setup:

```powershell
python app.py
```

The service starts on port `1072` by default.

**2. Open Swagger UI**

Open your browser and navigate to:

```text
http://localhost:1072/pcs/api/v1/ui/
```

Swagger UI displays the available API operations.

**3. Open the policy detection operation**

Find the `POST /detect` operation under the `policy` section.

Expand the operation to see its request details.

Click **Try it out** to enable the request editor.

**4. Submit text for policy detection**

In the request body editor, enter:

```json
{
  "text": "The policy requires organisations to reuse materials and reduce waste."
}
```

Click **Execute** to submit the request.

**5. Submit a web page for policy detection**

You can also analyse a web page by providing its URL.

In the request body editor, enter:

```json
{
  "url": "https://example.com"
}
```

Click **Execute** to submit the request.

**6. Inspect the response**

After execution, Swagger UI displays the HTTP response code and response body.

A successful request returns detected policy terms grouped by their PTV vocabulary URIs.

For example:

```json
{
  "https://w3id.org/ptv/ReusePolicy": {
    "count": 1,
    "entities": [
      {
        "term": "reuse conditions",
        "score": 91.9759213924408,
        "count": 1,
        "activity": [
          "reuse"
        ],
        "frequency_score": 4.115
      }
    ]
  }
}
```

The response fields describe the classification:

- `term`: detected policy term.
- `score`: semantic similarity to the matched PTV concept.
- `count`: number of occurrences of the detected term.
- `activity`: associated activity labels.
- `frequency_score`: average English word-frequency score of the term's lemmatized words.

The top-level `count` is the total number of detected occurrences grouped under that PTV vocabulary URI.

**You have successfully used Swagger UI to submit a policy detection request and inspect the classification results.**