# Quick XMLA MDSCHEMA_CUBES discovery call -- lists the real cube name(s)
# XMLA knows about for a given catalog. Used to debug a DAX SOAP Fault like
# "DAX query requires a cube property" that persists even after adding a
# <Cube> property -- to check whether the value being sent (ATSCALE_TABLE /
# a delivered query's modelName) actually matches a cube name XMLA
# recognizes for this catalog.
#
# Usage: scripts\1-setup\windows\discover-cubes.ps1 [catalogName]
# Defaults to ATSCALE_SCHEMA from config\.env if no catalog name is given.

param(
  [string]$Catalog
)

$envPath = Join-Path $PSScriptRoot "..\..\..\config\.env"
$envLines = Get-Content $envPath
$xmlaLine = $envLines | Where-Object { $_ -match '^XMLA_ENDPOINT=' }
$xmla = ($xmlaLine -split '=', 2)[1].Trim()

if (-not $Catalog) {
  $schemaLine = $envLines | Where-Object { $_ -match '^ATSCALE_SCHEMA=' }
  $Catalog = ($schemaLine -split '=', 2)[1].Trim()
}

if (-not $xmla) {
  Write-Error "Could not find XMLA_ENDPOINT in $envPath"
  exit 1
}
if (-not $Catalog) {
  Write-Error "No catalog given and ATSCALE_SCHEMA not set in $envPath -- pass one: scripts\1-setup\windows\discover-cubes.ps1 <catalogName>"
  exit 1
}

$body = @"
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Discover xmlns="urn:schemas-microsoft-com:xml-analysis">
      <RequestType>MDSCHEMA_CUBES</RequestType>
      <Restrictions><RestrictionList/></Restrictions>
      <Properties><PropertyList>
        <Catalog>$Catalog</Catalog>
      </PropertyList></Properties>
    </Discover>
  </soap:Body>
</soap:Envelope>
"@

Write-Host "Querying $xmla for cubes in catalog '$Catalog' ..."
[xml]$response = Invoke-RestMethod -Uri $xmla -Method Post -ContentType "text/xml; charset=utf-8" `
  -Headers @{SOAPAction="urn:schemas-microsoft-com:xml-analysis:Discover"} -Body $body

Write-Host "`n--- Raw response ---"
Write-Host $response.OuterXml

Write-Host "`n--- Cubes found ---"
$rows = $response.GetElementsByTagName("row")
if ($rows.Count -eq 0) {
  Write-Host "(no <row> elements -- check the raw response above, e.g. for a SOAP Fault)"
} else {
  foreach ($row in $rows) {
    $row.ChildNodes | ForEach-Object { Write-Host "$($_.LocalName): $($_.InnerText)" }
    Write-Host "---"
  }
}
