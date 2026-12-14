# Quick XMLA DBSCHEMA_CATALOGS discovery call -- lists the real catalog
# name(s)/id(s) this XMLA endpoint knows about. Used to debug a SOAP Fault
# like "Couldn't find schema named <catalogId>" from the load test, where the
# delivered query set's catalogId doesn't match a real catalog on this
# instance.
#
# Usage: scripts\1-setup\windows\discover-catalogs.ps1  (run from repo root, or anywhere --
# it locates config\.env relative to this script)

$envPath = Join-Path $PSScriptRoot "..\..\..\config\.env"
$envLine = Get-Content $envPath | Where-Object { $_ -match '^XMLA_ENDPOINT=' }
$xmla = ($envLine -split '=', 2)[1].Trim()

if (-not $xmla) {
  Write-Error "Could not find XMLA_ENDPOINT in $envPath"
  exit 1
}

$body = @"
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Discover xmlns="urn:schemas-microsoft-com:xml-analysis">
      <RequestType>DBSCHEMA_CATALOGS</RequestType>
      <Restrictions><RestrictionList/></Restrictions>
      <Properties><PropertyList/></Properties>
    </Discover>
  </soap:Body>
</soap:Envelope>
"@

Write-Host "Querying $xmla ..."
[xml]$response = Invoke-RestMethod -Uri $xmla -Method Post -ContentType "text/xml; charset=utf-8" `
  -Headers @{SOAPAction="urn:schemas-microsoft-com:xml-analysis:Discover"} -Body $body

Write-Host "`n--- Raw response ---"
Write-Host $response.OuterXml

Write-Host "`n--- Catalogs found ---"
$rows = $response.GetElementsByTagName("row")
if ($rows.Count -eq 0) {
  Write-Host "(no <row> elements -- check the raw response above, e.g. for a SOAP Fault)"
} else {
  foreach ($row in $rows) {
    $row.ChildNodes | ForEach-Object { Write-Host "$($_.LocalName): $($_.InnerText)" }
    Write-Host "---"
  }
}
