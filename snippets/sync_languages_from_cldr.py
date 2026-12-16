#!/usr/bin/env python3
#
# Copyright 2024 Google LLC All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS-IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
from youseedee import ucd_data
from collections import Counter

"""
Sync languages from CLDR dataset.

This script:
1. Reads from a local CLDR repository checkout
2. Downloads ISO 639-3 language data
3. Finds languages in CLDR with exemplar characters that are missing from our dataset
4. Resolves language names from ISO 639-3
5. Extracts exemplar characters from CLDR XML
6. Creates prototype protobuf files for new languages
"""

import argparse
import pathlib
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
from typing import Dict, Optional, Set, Tuple

import youseedee

ISO639_3_URL = "https://iso639-3.sil.org/sites/iso639-3/files/downloads/iso-639-3.tab"
LANG_DATA_DIR = (
    pathlib.Path(__file__).parent.parent / "Lib" / "gflanguages" / "data" / "languages"
)


def download_iso639_3(output_path: pathlib.Path) -> None:
    """Download ISO 639-3 tab-delimited file."""
    print(f"Downloading ISO 639-3 data to {output_path}...")
    req = urllib.request.Request(
        ISO639_3_URL,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
        },
    )
    with urllib.request.urlopen(req) as response:
        with open(output_path, "wb") as out_file:
            out_file.write(response.read())
    print(f"✓ Downloaded ISO 639-3 data")


def parse_iso639_3(iso_path: pathlib.Path) -> Dict[str, Dict[str, str]]:
    """Parse ISO 639-3 tab-delimited file.

    Returns a dict mapping language code to {name, scope, type, ...}
    """
    iso_data = {}
    with open(iso_path, "r", encoding="utf-8") as f:
        lines = f.readlines()
        if not lines:
            return iso_data

        # Parse header
        header = lines[0].strip().split("\t")

        for line in lines[1:]:
            fields = line.strip().split("\t")
            if len(fields) < 3:
                continue

            row = dict(zip(header, fields))
            lang_code = row.get("Id", "")
            if lang_code:
                iso_data[lang_code] = row

    return iso_data


def parse_cldr_exemplars(xml_path: pathlib.Path) -> Optional[Dict[str, str]]:
    """Extract exemplar characters from a CLDR XML file.

    Returns a dict with keys: base, auxiliary, marks, numerals, punctuation, index
    or None if no exemplar characters found.
    """
    exemplars = {}

    try:
        tree = ET.parse(xml_path)
        root = tree.getroot()

        # Navigate to exemplarCharacters elements
        # Path: ldml/characters/exemplarCharacters
        for exemplar_elem in root.findall(".//exemplarCharacters"):
            type_attr = exemplar_elem.get("type", "main")
            # Map CLDR type to our field names
            if type_attr == "main":
                field_name = "base"
            elif type_attr == "auxiliary":
                field_name = "auxiliary"
            elif type_attr in ["marks"]:
                field_name = "marks"
            elif type_attr in ["numbers", "digits"]:
                field_name = "numerals"
            elif type_attr == "punctuation":
                field_name = "punctuation"
            elif type_attr == "index":
                field_name = "index"
            else:
                continue  # Skip unknown types

            # Get the text content
            text = exemplar_elem.text
            if text and text != "↑↑↑":
                # Clean up the CLDR format - it uses {...} for multi-character sequences
                exemplars[field_name] = text.strip()[
                    1:-1
                ]  # Remove brackets at start and end
    except ET.ParseError as e:
        print(f"  Warning: Could not parse {xml_path.name}: {e}")
        return None
    except Exception as e:
        print(f"  Warning: Error reading {xml_path.name}: {e}")
        return None

    return exemplars if exemplars else None


def parse_locale_id(locale_id: str) -> Tuple[Optional[str], Optional[str]]:
    """Parse locale ID into language and script.

    Examples:
      "en" -> ("en", None)
      "zh_Hans" -> ("zh", "Hans")
      "kaa_Latn" -> ("kaa", "Latn")
    """
    if "_" in locale_id:
        parts = locale_id.split("_")
        lang = parts[0]
        script = parts[1] if len(parts[1]) == 4 else None
        if lang and len(lang) >= 2:
            return lang, script

    if len(locale_id) >= 2 and locale_id != "root":
        return locale_id, None

    return None, None


# You can write Perl in any language
UNICODE_SCRIPT_TO_ISO = {
    x.split(";")[2].strip(): x.split(";")[1].strip()
    for x in (youseedee.ucd_dir() / "PropertyValueAliases.txt").read_text().split("\n")
    if x.startswith("sc ;")
}


def get_script_for_language(exemplars: Dict[str, str]) -> str:
    """Get the most common script from a set of exemplars."""
    script_counter = Counter()
    for field_name, chars in exemplars.items():
        for char in chars:
            script = ucd_data(ord(char)).get("Script")
            if script and script != "Common":
                script_counter[UNICODE_SCRIPT_TO_ISO.get(script, script)] += 1

    if script_counter:
        return script_counter.most_common(1)[0][0]
    return "Latn"


def get_existing_languages() -> Set[Tuple[str, str]]:
    """Get set of (language, script) pairs we already have."""
    existing = set()

    for proto_file in LANG_DATA_DIR.glob("*.textproto"):
        name = proto_file.stem
        parts = name.split("_")
        if len(parts) == 2:
            lang, script = parts
            existing.add((lang, script))

    return existing


def process_exemplar_base(base_exemplars: str) -> Dict[str, str]:
    """Process base exemplars to extract standalone combining marks.
    
    Moves Mn (Mark, Nonspacing) characters that are not preceded by a letter
    to the marks field, with a dotted circle prefix. Ensures characters in the
    base field are separated by spaces.
    
    Returns a dict with 'base' and optionally 'marks' keys.
    """
    import unicodedata
    
    # Remove brackets if present
    if base_exemplars.startswith('[') and base_exemplars.endswith(']'):
        base_exemplars = base_exemplars[1:-1]
    
    # Parse the exemplar string character by character, handling {...} sequences
    result_chars = []
    marks = []
    i = 0
    
    while i < len(base_exemplars):
        char = base_exemplars[i]
        
        # Handle {...} sequences (multi-char combinations)
        if char == '{':
            end = base_exemplars.find('}', i)
            if end != -1:
                sequence = base_exemplars[i:end+1]
                result_chars.append(sequence)
                i = end + 1
                continue
        
        # Skip spaces in input
        if char == ' ':
            i += 1
            continue
        
        # Check if this is a combining mark (Mn category)
        try:
            category = unicodedata.category(char)
            if category == 'Mn':
                # This is a combining mark - check if previous char was a letter
                has_preceding_letter = False
                if result_chars:
                    prev_item = result_chars[-1]
                    # Get the last character from previous item
                    if prev_item.startswith('{'):
                        # It's a sequence, skip for now - keep it in base
                        result_chars.append(char)
                        i += 1
                        continue
                    else:
                        try:
                            prev_char = prev_item[-1] if prev_item else ''
                            if prev_char:
                                prev_category = unicodedata.category(prev_char)
                                has_preceding_letter = prev_category.startswith('L')
                        except:
                            pass
                
                if not has_preceding_letter:
                    # This is a standalone combining mark - move to marks with dotted circle
                    marks.append(f"\u25CC{char}")  # Dotted circle + mark
                    i += 1
                    continue
            
            result_chars.append(char)
        except:
            result_chars.append(char)
        
        i += 1
    
    # Join base characters with spaces
    base_str = ' '.join(result_chars).strip()
    result = {'base': base_str}
    
    if marks:
        result['marks'] = ' '.join(marks)
    
    return result


def create_language_proto(
    lang_code: str,
    script: str,
    name: str,
    exemplars: Dict[str, str],
    source_url: str = "",
) -> str:
    """Create a protobuf textproto string for a language."""
    name = name.replace('"', '\\"')

    proto_lines = [
        f'id: "{lang_code}_{script}"',
        f'language: "{lang_code}"',
        f'script: "{script}"',
        f'name: "{name}"',
        'region: "XX"  # FIXME: Add proper regions',
    ]

    # Process base exemplars to extract standalone marks
    if exemplars and 'base' in exemplars:
        processed = process_exemplar_base(exemplars['base'])
        exemplars['base'] = processed['base']
        if 'marks' in processed:
            # Merge with existing marks or create new
            if 'marks' in exemplars:
                exemplars['marks'] = processed['marks'] + ' ' + exemplars['marks']
            else:
                exemplars['marks'] = processed['marks']

    # Add exemplar characters
    if exemplars:
        proto_lines.append("exemplar_chars {")
        for field_name in [
            "base",
            "auxiliary",
            "marks",
            "numerals",
            "punctuation",
            "index",
        ]:
            if field_name in exemplars:
                chars = exemplars[field_name].replace('"', '\\"')
                proto_lines.append(f'  {field_name}: "{chars}"')
        proto_lines.append("}")

    # Add source
    if source_url:
        proto_lines.append(f'source: "{source_url}"')

    proto_lines.append("")
    return "\n".join(proto_lines)


def save_language_proto(
    lang_code: str, script: str, proto_content: str
) -> pathlib.Path:
    """Save a language proto file."""
    filename = f"{lang_code}_{script}.textproto"
    output_path = LANG_DATA_DIR / filename

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(proto_content)

    return output_path


def main():
    parser = argparse.ArgumentParser(
        description="Sync languages with exemplars from CLDR to our dataset."
    )
    parser.add_argument(
        "--cldr-path",
        type=pathlib.Path,
        default=pathlib.Path(__file__).parent.parent / "cldr",
        help="Path to CLDR repository checkout (default: ../cldr relative to this script)",
    )
    parser.add_argument(
        "--iso-path",
        type=pathlib.Path,
        default=pathlib.Path(tempfile.gettempdir()) / "iso-639-3.tab",
        help="Path to ISO 639-3 file (default: /tmp/iso-639-3.tab)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be done without creating files",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Limit number of new languages to create",
    )
    args = parser.parse_args()

    # Verify CLDR path exists
    if not args.cldr_path.exists():
        print(f"Error: CLDR path does not exist: {args.cldr_path}")
        print(
            "Please clone CLDR: git clone https://github.com/unicode-org/cldr.git ~/cldr"
        )
        return 1

    cldr_main_path = args.cldr_path / "common" / "main"
    if not cldr_main_path.exists():
        print(f"Error: CLDR main directory not found: {cldr_main_path}")
        return 1

    # Ensure output directory exists
    LANG_DATA_DIR.mkdir(parents=True, exist_ok=True)

    # Download ISO 639-3 data if needed
    if not args.iso_path.exists():
        download_iso639_3(args.iso_path)
    iso_data = parse_iso639_3(args.iso_path)

    existing_languages = get_existing_languages()

    print(f"\nScanning CLDR locales for exemplar characters in {cldr_main_path}...")

    # Find languages with exemplars that we don't have
    candidates = []

    # Scan all XML files in CLDR main directory
    for xml_file in sorted(cldr_main_path.glob("*.xml")):
        locale_id = xml_file.stem

        lang_code, script = parse_locale_id(locale_id)
        if lang_code is None:
            continue

        exemplars = parse_cldr_exemplars(xml_file)
        if not exemplars:
            continue

        # Assign script if not in locale_id
        if script is None:
            script = get_script_for_language(exemplars)

        # Skip if we already have this language
        if (lang_code, script) in existing_languages:
            continue

        # Try to parse exemplars
        if exemplars and "base" in exemplars:
            # Look up name in ISO 639-3
            iso_entry = iso_data.get(lang_code, {})
            name = iso_entry.get("Ref_Name")
            if not name:
                continue

            # Build source URL
            source_url = f"https://github.com/unicode-org/cldr/blob/main/common/main/{locale_id}.xml"

            candidates.append(
                {
                    "lang_code": lang_code,
                    "script": script,
                    "name": name,
                    "exemplars": exemplars,
                    "source": source_url,
                }
            )

    print(
        f"Found {len(candidates)} languages in CLDR with exemplar characters we don't have:"
    )

    created_count = 0
    for candidate in candidates:
        lang_code = candidate["lang_code"]
        script = candidate["script"]
        name = candidate["name"]
        exemplars = candidate["exemplars"]
        source = candidate["source"]

        print(f"\n  {lang_code}_{script}")
        print(f"    Name: {name}")
        print(f"    Script: {script}")
        if "base" in exemplars:
            base_preview = exemplars["base"][:60]
            print(f"    Base exemplars: {base_preview}...")

        if not args.dry_run:
            proto_content = create_language_proto(
                lang_code, script, name, exemplars, source
            )
            output_path = save_language_proto(lang_code, script, proto_content)
            print(f"    ✓ Created {output_path.name}")
            created_count += 1

            if args.limit and created_count >= args.limit:
                print(f"\nLimited to {args.limit} languages")
                break

    if args.dry_run:
        print("\n(Dry run: no files created)")
    else:
        print(f"\n✓ Created {created_count} new language files")
        if candidates:
            print(
                "\nReminder: Review and update the region: XX field before committing!"
            )

    return 0


if __name__ == "__main__":
    exit(main())
