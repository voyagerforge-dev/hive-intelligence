"""Synthetic specifications for the tests. Every name here is invented."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml


def write(path: Path, content: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    elif isinstance(content, str):
        path.write_text(content, encoding="utf-8")
    elif path.suffix in (".yaml", ".yml"):
        path.write_text(yaml.safe_dump(content, sort_keys=False), encoding="utf-8")
    else:
        path.write_text(json.dumps(content), encoding="utf-8")
    return path


def openapi() -> dict[str, Any]:
    return {
        "openapi": "3.1.0",
        "info": {"title": "Widget Service", "version": "2.0"},
        "servers": [{"url": "https://widgets.example.invalid"}],
        "tags": [{"name": "Widgets", "description": "Widgets and their parts."}],
        "paths": {
            "/widgets/{id}": {
                "parameters": [{"$ref": "#/components/parameters/Id"}],
                "get": {
                    "tags": ["Widgets"], "operationId": "getWidget", "summary": "Read a widget",
                    "responses": {
                        "200": {"description": "Found", "content": {"application/json": {
                            "schema": {"$ref": "#/components/schemas/Widget"}}}},
                        "404": {"$ref": "#/components/responses/Missing"},
                    },
                },
                "put": {
                    "tags": ["Widgets"], "operationId": "saveWidget",
                    "description": "Save | a widget.\n\n```\nnot a record fence\n```\n"
                                   '<a id="forged"></a>',
                    "requestBody": {"required": True, "content": {"application/json": {
                        "schema": {"type": "object"}}}},
                    "responses": {"200": {"description": "Saved"}},
                    "callbacks": {"changed": {"{$request.body#/url}": {"post": {
                        "summary": "A widget changed",
                        "requestBody": {"content": {"application/json": {
                            "schema": {"$ref": "#/components/schemas/Widget"}}}},
                        "responses": {"200": {"description": "ok"}},
                    }}}},
                },
            },
            "/health": {"get": {"responses": {"200": {"description": "Alive"}}}},
        },
        "webhooks": {"widgetRetired": {"post": {
            "summary": "A widget is retired", "responses": {"200": {"description": "ok"}}}}},
        "components": {
            "parameters": {"Id": {"name": "id", "in": "path", "required": True,
                                  "schema": {"type": "string"}}},
            "responses": {"Missing": {"description": "No such widget"}},
            "schemas": {
                "Widget": {
                    "type": "object", "required": ["id"],
                    "properties": {
                        "id": {"type": "string", "maxLength": 12},
                        "parts": {"type": "array", "items": {"$ref": "#/components/schemas/Part"}},
                        "default": {"type": "boolean"},
                        "owner": {"type": "object", "properties": {"name": {"type": "string"}}},
                    },
                },
                "Part": {"type": "object", "properties": {
                    "parent": {"$ref": "#/components/schemas/Widget"},
                    "code": {"enum": ["a|b", "c"], "type": "string"}}},
            },
        },
    }


XSD = """<?xml version="1.0" encoding="UTF-8"?>
<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:t="urn:example:orders"
           targetNamespace="urn:example:orders" elementFormDefault="qualified">
  <xs:annotation><xs:documentation>Orders of widgets.</xs:documentation></xs:annotation>
  <xs:element name="Order" type="t:OrderType"/>
  <xs:complexType name="OrderType">
    <xs:annotation><xs:documentation>One order.</xs:documentation></xs:annotation>
    <xs:sequence>
      <xs:element name="Number" type="t:Code"/>
      <xs:element name="Line" minOccurs="0" maxOccurs="unbounded">
        <xs:complexType>
          <xs:sequence>
            <xs:element name="Quantity" type="xs:int"/>
          </xs:sequence>
          <xs:attribute name="position" type="xs:int" use="required"/>
        </xs:complexType>
      </xs:element>
      <xs:choice>
        <xs:element name="Pickup" type="xs:string"/>
        <xs:element name="Delivery" type="xs:string"/>
      </xs:choice>
    </xs:sequence>
    <xs:attribute name="rush" type="xs:boolean"/>
  </xs:complexType>
  <xs:simpleType name="Code">
    <xs:restriction base="xs:string">
      <xs:maxLength value="10"/>
    </xs:restriction>
  </xs:simpleType>
</xs:schema>
"""

WSDL = """<?xml version="1.0" encoding="UTF-8"?>
<wsdl:definitions xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/"
    xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap/"
    xmlns:xs="http://www.w3.org/2001/XMLSchema"
    xmlns:s="urn:example:stock" targetNamespace="urn:example:stock" name="Stock">
  <wsdl:types>
    <xs:schema targetNamespace="urn:example:stock">
      <xs:element name="Ask"><xs:complexType><xs:sequence>
        <xs:element name="Item" type="xs:string"/>
      </xs:sequence></xs:complexType></xs:element>
      <xs:element name="Answer" type="xs:int"/>
      <xs:element name="Refusal" type="xs:string"/>
    </xs:schema>
  </wsdl:types>
  <wsdl:message name="In"><wsdl:part name="body" element="s:Ask"/></wsdl:message>
  <wsdl:message name="Out"><wsdl:part name="body" element="s:Answer"/></wsdl:message>
  <wsdl:message name="No"><wsdl:part name="body" element="s:Refusal"/></wsdl:message>
  <wsdl:portType name="StockPort">
    <wsdl:documentation>Stock questions.</wsdl:documentation>
    <wsdl:operation name="Count">
      <wsdl:documentation>Count one item.</wsdl:documentation>
      <wsdl:input message="s:In"/>
      <wsdl:output message="s:Out"/>
      <wsdl:fault name="refused" message="s:No"/>
    </wsdl:operation>
  </wsdl:portType>
  <wsdl:binding name="StockSoap" type="s:StockPort">
    <soap:binding style="document" transport="http://schemas.xmlsoap.org/soap/http"/>
    <wsdl:operation name="Count"><soap:operation soapAction="urn:Count"/></wsdl:operation>
  </wsdl:binding>
  <wsdl:service name="StockService"/>
</wsdl:definitions>
"""

# Invented values that look like credentials, built so that no scanner takes this file for one.
LIVE_TOKEN = "zq9" + "TestOnlyValue" + "4471xyz"
LIVE_PASSWORD = "corr3ct-" + "horse-staple"


def postman() -> dict[str, Any]:
    return {
        "info": {"name": "Widget calls",
                 "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"},
        "auth": {"type": "bearer", "bearer": [{"key": "token", "value": LIVE_TOKEN}]},
        "variable": [{"key": "baseUrl", "value": "https://widgets.example.invalid"},
                     {"key": "client_secret", "value": LIVE_PASSWORD}],
        "item": [
            {"name": "Widgets", "description": "Widget calls.", "item": [
                {"name": "Read", "request": {
                    "method": "GET",
                    "header": [{"key": "Authorization", "value": f"Bearer {LIVE_TOKEN}"},
                               {"key": "X-Trace", "value": "{{trace}}"}],
                    "url": {"raw": "{{baseUrl}}/widgets/:id?expand=parts",
                            "query": [{"key": "expand", "value": "parts"}],
                            "variable": [{"key": "id", "value": "7"}]}},
                 "response": [{"name": "Found", "code": 200, "status": "OK",
                               "body": '{"id": "7", "access_token": "' + LIVE_TOKEN + '"}'}]},
                {"name": "Sign in", "request": {
                    "method": "POST", "url": "{{baseUrl}}/token",
                    "body": {"mode": "urlencoded", "urlencoded": [
                        {"key": "grant_type", "value": "password"},
                        {"key": "password", "value": LIVE_PASSWORD}]}}},
            ]},
            {"name": "Ping", "request": "https://widgets.example.invalid/ping"},
        ],
    }


# A token that nothing about its place gives away inside a collection.
VAULT_VALUE = "ghp_" + "OpaqueStoredValue902" + "FakeOnly00000000"


def environment() -> dict[str, Any]:
    return {"name": "Widget test", "_postman_variable_scope": "environment", "values": [
        {"key": "baseUrl", "value": "https://widgets.example.invalid"},
        {"key": "station", "value": VAULT_VALUE, "type": "secret"}]}


def json_schema() -> dict[str, Any]:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "Parcel", "type": "object", "required": ["weight"],
        "properties": {"weight": {"type": "number"}, "label": {"$ref": "#/$defs/Label"}},
        "$defs": {"Label": {"type": "object", "properties": {"text": {"type": "string"}}}},
    }


def folder(root: Path) -> Path:
    """One folder with a specification of each format, and two files that are none."""
    write(root / "widgets.yaml", openapi())
    write(root / "parcel.json", json_schema())
    write(root / "orders.xsd", XSD)
    write(root / "stock.wsdl", WSDL)
    write(root / "postman" / "calls.json", postman())
    write(root / "README.md", "# Not a specification\n")
    write(root / "settings.json", {"colour": "blue"})
    return root
