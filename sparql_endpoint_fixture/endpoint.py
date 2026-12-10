"""pytest fixture for a HTTP SPARQL endpoint."""
import email.message
import http.client
import io
import os
import re
import urllib.error
import urllib.request
import urllib.response
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Pattern, Tuple, Union
from urllib.parse import parse_qs, urlparse

import pytest
import responses
from pyparsing import ParseException
from rdflib import Dataset, URIRef
from rdflib.plugins import sparql as sparql_options
from rdflib.plugins.sparql import prepareQuery
from rdflib.plugins.sparql.algebra import translateUpdate
from rdflib.plugins.sparql.parser import parseUpdate
from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.util import guess_format
from requests.structures import CaseInsensitiveDict

# Requests result in a return code, headers and body
RequestResult = Tuple[int, Dict[str, str], str]
EndpointURI = Union[str, Pattern]


@dataclass
class EndpointRequest:
    """An intercepted HTTP request, independent of the client library that sent it."""
    method: str
    url: str
    headers: CaseInsensitiveDict = field(default_factory=CaseInsensitiveDict)
    body: bytes = b''

    @property
    def path(self) -> str:
        return urlparse(self.url).path

    @property
    def querystring(self) -> Dict[str, List[str]]:
        return parse_qs(urlparse(self.url).query)


Handler = Callable[[EndpointRequest], RequestResult]
PredefinedResponse = Union[RequestResult, Handler]


def _as_bytes(body) -> bytes:
    if body is None:
        return b''
    if isinstance(body, str):
        return body.encode('utf-8')
    if hasattr(body, 'read'):
        return _as_bytes(body.read())
    return bytes(body)


def _uri_matches(uri: EndpointURI, url: str) -> bool:
    """Match like responses does: patterns against the full URL, strings ignoring the query."""
    if isinstance(uri, re.Pattern):
        return bool(uri.match(url))
    return url.split('?', 1)[0] == uri.split('?', 1)[0]


class Endpoint:
    """Handles SPARQL read/write queries."""

    def load_rdf(self, rdf_file_or_text: str, graph: str = None):
        """Load RDF data into graph."""
        rdf_format = 'turtle'
        if os.path.isfile(rdf_file_or_text):
            rdf_format = guess_format(rdf_file_or_text)
            with open(rdf_file_or_text, "r", encoding='utf-8') as rdf_file:
                rdf = rdf_file.read()
        else:
            rdf = rdf_file_or_text
        if graph:
            self.graph.graph(URIRef(graph)).parse(data=rdf, format=rdf_format)
        else:
            # Default graph
            self.graph.parse(data=rdf, format=rdf_format)

    def __init__(self, uri: EndpointURI, initial_data: list, **kwargs):
        self.uri = uri
        self.predefined = kwargs.get('predefined', {})
        # maplib-backed store (provided by rdflib-maplib)
        self.graph = Dataset(store='maplib')
        # To work in isolation, disable loading external data
        sparql_options.SPARQL_LOAD_GRAPHS = False
        if 'default_graph_union' in kwargs:
            sparql_options.SPARQL_DEFAULT_GRAPH_UNION = kwargs['default_graph_union']
        for arg in initial_data:
            if isinstance(arg, dict):
                for graph_name, payload in arg.items():
                    self.load_rdf(payload, graph=graph_name)
            else:
                self.load_rdf(arg)

        # TODO handle GET/PUT/DELETE/POST/HEAD/PATCH for Graph Protocol
        # https://www.w3.org/TR/2013/REC-sparql11-http-rdf-update-20130321/

    def matches(self, request: EndpointRequest) -> bool:
        """True if this endpoint serves the request."""
        return request.method in ('GET', 'POST') and _uri_matches(self.uri, request.url)

    def handle(self, request: EndpointRequest) -> RequestResult:
        """Produce (status, headers, body) for an intercepted request."""
        if request.method == 'POST':
            status, headers, text = self._handle_post(request)
        else:
            status, headers, text = self._handle_get(request)
        return status, {k: v for k, v in headers.items() if v is not None}, text

    def _predefined_value(self, path: str) -> PredefinedResponse:
        """Determine if path is an exact or regex match for a predefined handler."""
        if path in self.predefined:
            return self.predefined[path]
        return next(
            (value
             for regex, value in self.predefined.items()
             if isinstance(regex, re.Pattern) and regex.fullmatch(path)),
            None)

    @staticmethod
    def _predefined_response(
            predefined_response: PredefinedResponse,
            request: EndpointRequest) -> RequestResult:
        """Determine a static or dynamic predefined response."""
        if callable(predefined_response):
            return predefined_response(request)
        return predefined_response

    def _handle_post(self, request: EndpointRequest) -> RequestResult:
        qs = request.querystring
        content_type = (request.headers.get('Content-Type') or '').split(';')[0].strip()
        predefined_match = self._predefined_value(request.path)
        if predefined_match is not None:
            return self._predefined_response(predefined_match, request)
        if content_type == 'application/x-www-form-urlencoded':
            parsed_body = parse_qs(request.body.decode('utf-8'))
            if 'query' in parsed_body:
                return self._process_query(parsed_body['query'][0], results_format=request.headers.get('Accept'),
                                           graph_uris=qs.get('default-graph-uri'),
                                           named_graph_uris=qs.get('named-graph-uri'))
            if 'update' in parsed_body:
                return self._process_update(parsed_body['update'][0],
                                            graph_uris=qs.get('using-graph-uri'),
                                            named_graph_uris=qs.get('using-named-graph-uri'))
            return 400, {}, "Unable to parse request body"
        if content_type == 'application/sparql-query':
            return self._process_query(request.body.decode('utf-8'), results_format=request.headers.get('Accept'),
                                       graph_uris=qs.get('default-graph-uri'),
                                       named_graph_uris=qs.get('named-graph-uri'))
        if content_type == 'application/sparql-update':
            return self._process_update(request.body.decode('utf-8'),
                                        graph_uris=qs.get('using-graph-uri'),
                                        named_graph_uris=qs.get('using-named-graph-uri'))
        return 415, {}, f"Unrecognized content type: {content_type}"

    def _handle_get(self, request: EndpointRequest) -> RequestResult:
        qs = request.querystring
        predefined_match = self._predefined_value(request.path)
        if predefined_match is not None:
            return self._predefined_response(predefined_match, request)
        if 'query' in qs:
            return self._process_query(qs['query'][0], results_format=request.headers.get('Accept'),
                                       graph_uris=qs.get('default-graph-uri'),
                                       named_graph_uris=qs.get('named-graph-uri'))
        if 'update' in qs:
            return self._process_update(qs['update'][0],
                                        graph_uris=qs.get('using-graph-uri'),
                                        named_graph_uris=qs.get('using-named-graph-uri'))
        return 400, {}, "Unable to parse request"

    TABLE_MEDIA_TYPES = {
        'text/plain': 'txt',
        'text/tab-separated-values': 'txt',
        'text/csv': 'csv',
        'application/json': 'json',
        'application/sparql-results+json': 'json',
        'application/sparql-results+xml': 'xml'
    }

    RDF_MEDIA_TYPES = {
        'text/plain': 'txt',
        'text/csv': 'csv',
        'text/turtle': 'turtle',
        'application/json': 'json',
        'application/ld+json': 'json',
        'application/rdf+xml': 'xml'
    }

    ASK_MEDIA_TYPES = {
        'application/json': 'json',
        'application/sparql-results+xml': 'xml'
    }

    @staticmethod
    def _resolve_media_type(table, all_types, default=None):
        return next((table.get(choice) for choice in (all_types or default).split(',') if choice in table), None)

    def _process_query(self, query, results_format=None,
                      graph_uris=None, named_graph_uris=None) -> Tuple[int, dict, str]:
        try:
            parsed_query = prepareQuery(query)
        except ParseException as pe:
            return 400, {}, f"Malformed query: {pe} in {query}"

        # Replace query dataset clause with graph_uris (FROM) and named_graph_uris (FROM NAMED)
        # No attempt is made to merge the dataset clause already in the query with graph names
        # provided in the request parameters
        if graph_uris is not None or named_graph_uris is not None:
            parsed_query.algebra.datasetClause = \
                [CompValue(name='DatasetClause', vars=set(), default=URIRef(uri)) for uri in (graph_uris or [])] + \
                [CompValue(name='DatasetClause', vars=set(), named=URIRef(uri)) for uri in (named_graph_uris or [])]

        # parsed_query.algebra.name will be SelectQuery, ConstructQuery or AskQuery
        if parsed_query.algebra.name == 'SelectQuery':
            mapped_format = self._resolve_media_type(self.TABLE_MEDIA_TYPES, results_format,
                                                    'application/sparql-results+xml')
        elif parsed_query.algebra.name == 'ConstructQuery':
            mapped_format = self._resolve_media_type(self.RDF_MEDIA_TYPES, results_format,
                                                    'application/rdf+xml')
        else:
            # Ask
            mapped_format = self._resolve_media_type(self.ASK_MEDIA_TYPES, results_format,
                                                    'application/sparql-results+xml')

        if mapped_format is None:
            return 415, {}, f"Unsupported result type {results_format}"

        try:
            results = self.graph.query(parsed_query)
            if parsed_query.algebra.name == 'SelectQuery':
                return 200, {'Content-type': results_format}, \
                       results.serialize(format=mapped_format).decode('utf-8')
            if parsed_query.algebra.name == 'ConstructQuery':
                return 200, {'Content-type': results_format}, \
                       results.graph.serialize(format=mapped_format)
            return 200, {'Content-type': results_format}, \
                    results.serialize(format=mapped_format).decode('utf-8')
        except Exception as e:
            return 500, {}, f"Error {e} occurred when evaluating {query}"

    def _process_update(self, query, graph_uris=None, named_graph_uris=None) -> (int, dict, str):
        try:
            parsed_query = translateUpdate(parseUpdate(query))
        except ParseException as pe:
            return 400, {}, f"Malformed UPDATE: {pe} in {query}"

        # Replace query USING clause with graph_uris (FROM) and named_graph_uris (FROM NAMED)
        # No attempt is made to merge the USING clause already in the query with graph names
        # provided in the request parameters
        if graph_uris is not None or named_graph_uris is not None:
            parsed_query.algebra[0].datasetClause = \
                [CompValue(name='DatasetClause', vars=set(), default=URIRef(uri)) for uri in (graph_uris or [])] + \
                [CompValue(name='DatasetClause', vars=set(), named=URIRef(uri)) for uri in (named_graph_uris or [])]
            print(parsed_query.__dict__)

        try:
            self.graph.update(parsed_query)
        except Exception as e:
            return 500, {}, f"Error {e} occurred when evaluating {query}"
        return 200, {}, "Updated"


class _UrllibEndpointHandler(urllib.request.BaseHandler):
    """Serves urllib requests (as sent by SPARQLWrapper) from the registered endpoints."""

    handler_order = 100  # Before the default HTTP(S) handlers

    def __init__(self, router: '_EndpointRouter'):
        self.router = router

    def _open(self, req: urllib.request.Request):
        request = EndpointRequest(method=req.get_method(),
                                  url=req.full_url,
                                  headers=CaseInsensitiveDict(req.header_items()),
                                  body=_as_bytes(req.data))
        endpoint = self.router.find(request)
        if endpoint is None:
            raise urllib.error.URLError(
                f"Connection refused by sparql_endpoint fixture: {req.get_method()} {req.full_url}")
        status, headers, text = endpoint.handle(request)
        message = email.message.Message()
        for name, value in headers.items():
            message[name] = value
        response = urllib.response.addinfourl(io.BytesIO(_as_bytes(text)), message, req.full_url, status)
        response.msg = http.client.responses.get(status, '')
        return response

    http_open = _open
    https_open = _open


class _EndpointRouter:
    """Intercepts requests (via responses) and urllib calls, dispatching them to endpoints."""

    def __init__(self):
        self.endpoints: List[Endpoint] = []
        self.requests_mock = responses.RequestsMock(assert_all_requests_are_fired=False)
        self._saved_opener = None

    def start(self):
        self.requests_mock.start()
        self._saved_opener = urllib.request._opener  # pylint: disable=protected-access
        # An empty ProxyHandler keeps urllib from routing requests to a proxy
        urllib.request.install_opener(
            urllib.request.build_opener(urllib.request.ProxyHandler({}), _UrllibEndpointHandler(self)))

    def stop(self):
        urllib.request.install_opener(self._saved_opener)
        self.requests_mock.stop()
        self.requests_mock.reset()

    def find(self, request: EndpointRequest) -> Optional[Endpoint]:
        return next((endpoint for endpoint in reversed(self.endpoints) if endpoint.matches(request)), None)

    def add(self, endpoint: Endpoint) -> Endpoint:
        self.endpoints.append(endpoint)
        for method in (responses.GET, responses.POST):
            self.requests_mock.add_callback(method, endpoint.uri, callback=self._requests_callback(endpoint))
        return endpoint

    @staticmethod
    def _requests_callback(endpoint: Endpoint):
        def callback(prepared) -> RequestResult:
            return endpoint.handle(EndpointRequest(method=prepared.method,
                                                   url=prepared.url,
                                                   headers=CaseInsensitiveDict(prepared.headers),
                                                   body=_as_bytes(prepared.body)))
        return callback


@pytest.fixture
def sparql_endpoint():
    """Intercept HTTP requests (requests and urllib) to SPARQL endpoints, disable on teardown."""
    router = _EndpointRouter()
    router.start()

    yield lambda uri, initial_data, **kwargs: router.add(Endpoint(uri, initial_data, **kwargs))

    router.stop()
