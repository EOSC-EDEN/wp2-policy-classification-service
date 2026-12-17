# Policy Detection and Classification API

## Overview

The Policy Detection and Classification Service provides an API for detecting policy-related terms in text or on web pages.

The API supports two input methods:

- **URL-based detection:** Retrieve and analyse the content of a web page.
- **Text-based detection:** Analyse directly submitted text.

| Property | Value |
|---|---|
| OpenAPI Version | 3.0.3 |
| Base URL | `http://localhost:1072/pcs/api/v1` |
| Content Type | `application/json` |

## Endpoint

### `POST /detect`

Detects policy-related terms within a given text or web page.

**Operation ID:** `detect_policy`

**Tag:** `policy`

### Request

The request body must contain either a `url` or a `text` property.

**Content-Type:** `application/json`

#### Option 1: Detection by URL

Provide the URL of a web page to be analysed.

```json
{
  "url": "https://example.com"
}
```

| Parameter | Type | Required | Description |
|---|---|---|---|
| `url` | string (URI) | Yes | URL of the web page to analyse. |

#### Option 2: Detection by Text

Provide the text to be analysed directly.

```json
{
  "text": "This policy describes the terms and conditions for data sharing and reuse."
}
```

| Parameter | Type | Required | Description |
|---|---|---|---|
| `text` | string | Yes | Text content to analyse for policy-related terms. |

**Note:** Each request must contain exactly one of the two supported input properties. Additional properties are not allowed.

### Response

### Response

#### `200 OK` – Successful Detection

The response contains the detected policy-related terms, grouped by their corresponding concepts from the **Policy Type Vocabulary (PTV)**.

**Important:** The JSON object keys are PTV vocabulary URIs (e.g. `https://w3id.org/ptv/ReusePolicy`). Each key identifies a policy type and contains the corresponding detection results.

Example response:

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

#### Response Fields

| Field | Type | Description |
|---|---|---|
| `https://w3id.org/ptv/{PolicyType}` | object | PTV vocabulary URI identifying the classified policy type. |
| `count` | integer | Total number of detected occurrences assigned to this policy type. |
| `entities` | array | List of detected policy-related terms. |
| `entities[].term` | string | Detected policy-related term as found in the analysed content. |
| `entities[].score` | number | Semantic similarity score (0–100) indicating how closely the detected term matches the assigned PTV concept. Exact vocabulary label matches receive 100. Semantic matches below the configured threshold of 80 are not accepted. |
| `entities[].count` | integer | Number of occurrences of the detected term in the analysed content. |
| `entities[].activity` | array of strings | Activities associated with the detected term, based on the service's activity mappings. |
| `entities[].frequency_score` | number | Average Zipf word frequency of the detected term, calculated from the lemmatized words using the `wordfreq` library and English frequency data. Higher values indicate more commonly used words. |

The response can contain multiple PTV vocabulary URIs, each representing a different policy type.


**Understanding the scores**

The `score` and `frequency_score` measure different aspects of a detected term:

- **Score:** Measures how well the term matches a concept in the Policy Type Vocabulary.
- **Frequency score:** Measures how common the words in the detected term are in general English usage.

Both scores are independent and should not be interpreted interchangeably. The frequency score does not indicate the frequency of a policy term within the analysed document; that information is provided by `count`.

#### Vocabulary

The service uses the **[Policy Type Vocabulary (PTV)](https://w3id.org/ptv/)** to classify detected policy-related terms.

PTV vocabulary URIs serve as the keys in the JSON response, providing a machine-readable link between detection results and standardized policy concepts. This enables downstream applications to interpret and process policy classifications consistently.

#### `404 Not Found` – Resource Not Found

Returned when the requested URL or resource cannot be found.

## Examples

### Detect policy terms on a web page

```bash
curl -X POST \
  http://localhost:1072/pcs/api/v1/detect \
  -H "Content-Type: application/json" \
  -d '{
    "url": "https://example.com"
  }'
```

### Detect policy terms in text

```bash
curl -X POST \
  http://localhost:1072/pcs/api/v1/detect \
  -H "Content-Type: application/json" \
  -d '{
    "text": "This policy describes the terms and conditions for data sharing and reuse."
  }'
```

## OpenAPI Specification

The API is described using the OpenAPI 3.0.3 specification.

| Schema | Description |
|---|---|
| `DetectByUrl` | Request schema for URL-based detection. |
| `DetectByText` | Request schema for text-based detection. |
| `PolicyTerms` | Response schema containing the detection and classification results. |

## Development Server

The API is available locally at:

`http://localhost:1072/pcs/api/v1`

The endpoint can be accessed at:

`http://localhost:1072/pcs/api/v1/detect`