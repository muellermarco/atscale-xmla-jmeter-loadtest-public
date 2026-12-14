# Tries several XMLA Execute envelope variants for a single DAX query
# against the real endpoint, to find which shape AtScale actually accepts.
# Triggered by: SOAP Fault "DAX query requires a cube property" persisting
# even after adding <Cube>(model name)</Cube> to the PropertyList (that
# name was confirmed correct via MDSCHEMA_CUBES discovery), so something
# else about the envelope shape/order/session is what's actually wrong, not
# the value.
#
# Usage: scripts\1-setup\windows\probe-dax-envelope.ps1
# Prints each variant's HTTP status + first ~300 chars of the response body.

$envPath = Join-Path $PSScriptRoot "..\..\..\config\.env"
$envLines = Get-Content $envPath
$xmla = (($envLines | Where-Object { $_ -match '^XMLA_ENDPOINT=' }) -split '=', 2)[1].Trim()
$catalog = (($envLines | Where-Object { $_ -match '^ATSCALE_SCHEMA=' }) -split '=', 2)[1].Trim()
$cube = (($envLines | Where-Object { $_ -match '^ATSCALE_TABLE=' }) -split '=', 2)[1].Trim()

# A short, cheap DAX statement -- just needs to be valid DAX against the
# real model, doesn't need to be one of the recorded queries.
$statement = "EVALUATE ROW(`"n`", 1)"

function Invoke-Probe {
  param([string]$Name, [string]$Body)
  Write-Host "`n=== $Name ===" -ForegroundColor Cyan
  try {
    $resp = Invoke-WebRequest -Uri $xmla -Method Post -ContentType "text/xml; charset=utf-8" `
      -Headers @{SOAPAction="urn:schemas-microsoft-com:xml-analysis:Execute"} -Body $Body `
      -SkipHttpErrorCheck
    Write-Host "HTTP $($resp.StatusCode)"
    $text = $resp.Content
    Write-Host $text.Substring(0, [Math]::Min(400, $text.Length))
  } catch {
    Write-Host "Request error: $_" -ForegroundColor Red
  }
}

# Variant 1: current repo shape -- Catalog, Cube, Format
Invoke-Probe "1: Catalog + Cube + Format=Tabular" @"
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>$statement</Statement></Command>
      <Properties><PropertyList>
        <Catalog>$catalog</Catalog>
        <Cube>$cube</Cube>
        <Format>Tabular</Format>
      </PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>
"@

# Variant 2: Cube before Catalog
Invoke-Probe "2: Cube before Catalog" @"
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>$statement</Statement></Command>
      <Properties><PropertyList>
        <Cube>$cube</Cube>
        <Catalog>$catalog</Catalog>
        <Format>Tabular</Format>
      </PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>
"@

# Variant 3: CubeName instead of Cube
Invoke-Probe "3: CubeName instead of Cube" @"
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>$statement</Statement></Command>
      <Properties><PropertyList>
        <Catalog>$catalog</Catalog>
        <CubeName>$cube</CubeName>
        <Format>Tabular</Format>
      </PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>
"@

# Variant 4: Catalog set to the cube name itself (no separate Cube property)
Invoke-Probe "4: Catalog=cube name, no Cube property" @"
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>$statement</Statement></Command>
      <Properties><PropertyList>
        <Catalog>$cube</Catalog>
        <Format>Tabular</Format>
      </PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>
"@

# Variant 5: DbPropMsmdCube (SSAS Tabular's actual internal property name for cube)
Invoke-Probe "5: DbPropMsmdCube" @"
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>$statement</Statement></Command>
      <Properties><PropertyList>
        <Catalog>$catalog</Catalog>
        <DbPropMsmdCube>$cube</DbPropMsmdCube>
        <Format>Tabular</Format>
      </PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>
"@

Write-Host "`nDone. Whichever variant returned HTTP 200 with real tabular data (not a soap:Fault) is the correct shape." -ForegroundColor Yellow
