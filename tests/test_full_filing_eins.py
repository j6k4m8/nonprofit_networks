import traceback
from nonprofit_networks import ProPublicaClient


def test_parse_three_eins():
    client = ProPublicaClient(debug=False)
    eins = ["133238657", "721288663", "611452994"]
    errors = {}

    for ein in eins:
        try:
            print(f"Fetching filing for EIN {ein} (2022)")
            filing = client.get_full_filing(ein, 2022)
            # Basic smoke assertions
            assert filing.Return.ReturnHeader.Filer.BusinessName.BusinessNameLine1Txt
            print(f"Parsed filing for {ein} successfully.")
        except Exception as e:
            print(f"Error parsing EIN {ein}: {e.__class__.__name__}: {e}")
            traceback.print_exc()
            errors[ein] = e

    # Fail the test if any errors occurred so CI catches it; keep errors printed above
    assert not errors, f"Parsing failed for EINs: {list(errors.keys())}"
