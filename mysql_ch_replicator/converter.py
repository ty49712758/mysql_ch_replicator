import struct
import json
import uuid
import sqlparse
import re
import datetime
import zoneinfo
from pyparsing import Suppress, CaselessKeyword, Word, alphas, alphanums, delimitedList
import copy

from .table_structure import TableStructure, TableField
from .enum import (
    parse_mysql_enum, EnumConverter,
    parse_enum_or_set_field,
    extract_enum_or_set_values
)
from .mysql_api import MySQLApi
from .clickhouse_api import (
    comment_clause, modify_comment_clause, escape_clickhouse_string, default_clause,
    DEFAULT_REMOVAL_ALREADY_APPLIED_ERRORS,
)

from logging import getLogger

logger = getLogger(__name__)


CHARSET_MYSQL_TO_PYTHON = {
    'armscii8': None,          # ARMSCII-8 is not directly supported in Python
    'ascii': 'ascii',
    'big5': 'big5',
    'binary': 'latin1',        # Treat binary data as Latin-1 in Python
    'cp1250': 'cp1250',
    'cp1251': 'cp1251',
    'cp1256': 'cp1256',
    'cp1257': 'cp1257',
    'cp850': 'cp850',
    'cp852': 'cp852',
    'cp866': 'cp866',
    'cp932': 'cp932',
    'dec8': 'latin1',          # DEC8 is similar to Latin-1
    'eucjpms': 'euc_jp',       # Map to EUC-JP
    'euckr': 'euc_kr',
    'gb18030': 'gb18030',
    'gb2312': 'gb2312',
    'gbk': 'gbk',
    'geostd8': None,           # GEOSTD8 is not directly supported in Python
    'greek': 'iso8859_7',
    'hebrew': 'iso8859_8',
    'hp8': None,               # HP8 is not directly supported in Python
    'keybcs2': None,           # KEYBCS2 is not directly supported in Python
    'koi8r': 'koi8_r',
    'koi8u': 'koi8_u',
    'latin1': 'cp1252',        # MySQL's latin1 corresponds to Windows-1252
    'latin2': 'iso8859_2',
    'latin5': 'iso8859_9',
    'latin7': 'iso8859_13',
    'macce': 'mac_latin2',
    'macroman': 'mac_roman',
    'sjis': 'shift_jis',
    'swe7': None,              # SWE7 is not directly supported in Python
    'tis620': 'tis_620',
    'ucs2': 'utf_16',          # UCS-2 can be mapped to UTF-16
    'ujis': 'euc_jp',
    'utf16': 'utf_16',
    'utf16le': 'utf_16_le',
    'utf32': 'utf_32',
    'utf8mb3': 'utf_8',        # Both utf8mb3 and utf8mb4 can be mapped to UTF-8
    'utf8mb4': 'utf_8',
    'utf8': 'utf_8',
}


def convert_bytes(obj):
    if isinstance(obj, dict):
        new_obj = {}
        for k, v in obj.items():
            new_key = k.decode('utf-8') if isinstance(k, bytes) else k
            new_value = convert_bytes(v)
            new_obj[new_key] = new_value
        return new_obj
    elif isinstance(obj, (tuple, list)):
        new_obj = []
        for item in obj:
            new_obj.append(convert_bytes(item))
        if isinstance(obj, tuple):
            return tuple(new_obj)
        return new_obj
    elif isinstance(obj, bytes):
        return obj.decode('utf-8')
    else:
        return obj


def parse_mysql_point(binary):
    """
    Parses the binary representation of a MySQL POINT data type
    and returns a tuple (x, y) representing the coordinates.

    :param binary: The binary data representing the POINT.
    :return: A tuple (x, y) with the coordinate values.
    """
    if binary is None:
        return 0, 0

    if len(binary) == 21:
        # No SRID. Proceed as per WKB POINT
        # Read the byte order
        byte_order = binary[0]
        if byte_order == 0:
            endian = '>'
        elif byte_order == 1:
            endian = '<'
        else:
            raise ValueError("Invalid byte order in WKB POINT")
        # Read the WKB Type
        wkb_type = struct.unpack(endian + 'I', binary[1:5])[0]
        if wkb_type != 1:  # WKB type 1 means POINT
            raise ValueError("Not a WKB POINT type")
        # Read X and Y coordinates
        x = struct.unpack(endian + 'd', binary[5:13])[0]
        y = struct.unpack(endian + 'd', binary[13:21])[0]
    elif len(binary) == 25:
        # With SRID included
        # First 4 bytes are the SRID
        srid = struct.unpack('>I', binary[0:4])[0]  # SRID is big-endian
        # Next byte is byte order
        byte_order = binary[4]
        if byte_order == 0:
            endian = '>'
        elif byte_order == 1:
            endian = '<'
        else:
            raise ValueError("Invalid byte order in WKB POINT")
        # Read the WKB Type
        wkb_type = struct.unpack(endian + 'I', binary[5:9])[0]
        if wkb_type != 1:  # WKB type 1 means POINT
            raise ValueError("Not a WKB POINT type")
        # Read X and Y coordinates
        x = struct.unpack(endian + 'd', binary[9:17])[0]
        y = struct.unpack(endian + 'd', binary[17:25])[0]
    else:
        raise ValueError("Invalid binary length for WKB POINT")
    return (x, y)


def parse_mysql_polygon(binary):
    """
    Parses the binary representation of a MySQL POLYGON data type
    and returns a list of tuples [(x1,y1), (x2,y2), ...] representing the polygon vertices.

    :param binary: The binary data representing the POLYGON.
    :return: A list of tuples with the coordinate values.
    """
    if binary is None:
        return []

    # Determine if SRID is present (25 bytes for header with SRID, 21 without)
    has_srid = len(binary) > 25
    offset = 4 if has_srid else 0

    # Read byte order
    byte_order = binary[offset]
    if byte_order == 0:
        endian = '>'
    elif byte_order == 1:
        endian = '<'
    else:
        raise ValueError("Invalid byte order in WKB POLYGON")

    # Read WKB Type
    wkb_type = struct.unpack(endian + 'I', binary[offset + 1:offset + 5])[0]
    if wkb_type != 3:  # WKB type 3 means POLYGON
        raise ValueError("Not a WKB POLYGON type")

    # Read number of rings (polygons can have holes)
    num_rings = struct.unpack(endian + 'I', binary[offset + 5:offset + 9])[0]
    if num_rings == 0:
        return []

    # Read the first ring (outer boundary)
    ring_offset = offset + 9
    num_points = struct.unpack(endian + 'I', binary[ring_offset:ring_offset + 4])[0]
    points = []
    
    # Read each point in the ring
    for i in range(num_points):
        point_offset = ring_offset + 4 + (i * 16)  # 16 bytes per point (8 for x, 8 for y)
        x = struct.unpack(endian + 'd', binary[point_offset:point_offset + 8])[0]
        y = struct.unpack(endian + 'd', binary[point_offset + 8:point_offset + 16])[0]
        points.append((x, y))

    return points


def parse_mysql_multipolygon(binary):
    """
    Parses the binary representation of a MySQL MULTIPOLYGON data type
    and returns a list of polygons, where each polygon is a list of tuples 
    [(x1,y1), (x2,y2), ...] representing the polygon vertices.

    :param binary: The binary data representing the MULTIPOLYGON.
    :return: A list of lists of tuples with the coordinate values.
    """
    if binary is None:
        return []

    # Determine if SRID is present
    has_srid = len(binary) > 25
    offset = 4 if has_srid else 0

    # Read byte order
    byte_order = binary[offset]
    if byte_order == 0:
        endian = '>'
    elif byte_order == 1:
        endian = '<'
    else:
        raise ValueError("Invalid byte order in WKB MULTIPOLYGON")

    # Read WKB Type
    wkb_type = struct.unpack(endian + 'I', binary[offset + 1:offset + 5])[0]
    if wkb_type != 6:  # WKB type 6 means MULTIPOLYGON
        raise ValueError("Not a WKB MULTIPOLYGON type")

    # Read number of polygons
    num_polygons = struct.unpack(endian + 'I', binary[offset + 5:offset + 9])[0]
    if num_polygons == 0:
        return []

    polygons = []
    current_offset = offset + 9

    for polygon_idx in range(num_polygons):
        # Each polygon starts with its own WKB header
        # Read byte order for this polygon
        polygon_byte_order = binary[current_offset]
        if polygon_byte_order == 0:
            polygon_endian = '>'
        elif polygon_byte_order == 1:
            polygon_endian = '<'
        else:
            raise ValueError("Invalid byte order in WKB POLYGON within MULTIPOLYGON")

        # Read WKB Type for this polygon
        polygon_wkb_type = struct.unpack(polygon_endian + 'I', binary[current_offset + 1:current_offset + 5])[0]
        if polygon_wkb_type != 3:  # WKB type 3 means POLYGON
            raise ValueError("Not a WKB POLYGON type within MULTIPOLYGON")

        # Read number of rings for this polygon
        num_rings = struct.unpack(polygon_endian + 'I', binary[current_offset + 5:current_offset + 9])[0]
        if num_rings == 0:
            polygons.append([])
            current_offset += 9
            continue

        # Read the first ring (outer boundary) of this polygon
        ring_offset = current_offset + 9
        num_points = struct.unpack(polygon_endian + 'I', binary[ring_offset:ring_offset + 4])[0]
        points = []

        # Read each point in the ring
        for i in range(num_points):
            point_offset = ring_offset + 4 + (i * 16)  # 16 bytes per point (8 for x, 8 for y)
            x = struct.unpack(polygon_endian + 'd', binary[point_offset:point_offset + 8])[0]
            y = struct.unpack(polygon_endian + 'd', binary[point_offset + 8:point_offset + 16])[0]
            points.append((x, y))

        polygons.append(points)

        # Move to next polygon
        # Skip the current polygon's data: header (9 bytes) + ring header (4 bytes) + points (16 bytes each)
        current_offset = ring_offset + 4 + (num_points * 16)

        # Skip any additional rings (holes) for this polygon
        for ring_idx in range(1, num_rings):
            ring_num_points = struct.unpack(polygon_endian + 'I', binary[current_offset:current_offset + 4])[0]
            current_offset += 4 + (ring_num_points * 16)

    return polygons


def strip_sql_name(name):
    name = name.strip()
    if name.startswith('`'):
        name = name[1:]
    if name.endswith('`'):
        name = name[:-1]
    return name


def split_high_level(data, delimiter):
    """
    Split a string by a delimiter, ignoring delimiters inside parentheses or quotes.
    
    This function performs a context-aware split, respecting nested structures:
    - Delimiters inside parentheses () are ignored
    - Delimiters inside single quotes '' are ignored
    - Handles nested parentheses at any depth
    
    Args:
        data (str): The string to split
        delimiter (str): The character to split on (typically ',' or ';')
    
    Returns:
        list[str]: List of split segments with whitespace stripped
    
    Examples:
        >>> split_high_level("a,b(c,d),e", ",")
        ['a', 'b(c,d)', 'e']
        
        >>> split_high_level("name varchar(100) DEFAULT 'a,b',id int", ",")
        ["name varchar(100) DEFAULT 'a,b'", 'id int']
    """
    if not data:
        return []

    segments = []
    current_segment = []
    paren_depth = 0
    in_quotes = False

    for i, char in enumerate(data):
        # Handle quote toggling (ignore escaped quotes)
        if char == "'" and (i == 0 or data[i - 1] != '\\'):
            in_quotes = not in_quotes
            current_segment.append(char)
            continue

        # Track parentheses depth only outside quotes
        if not in_quotes:
            if char == '(':
                paren_depth += 1
            elif char == ')':
                paren_depth -= 1

        # Split only at top level (outside parentheses and quotes)
        if char == delimiter and paren_depth == 0 and not in_quotes:
            segment_text = ''.join(current_segment).strip()
            if segment_text:  # Only add non-empty segments
                segments.append(segment_text)
            current_segment = []
            continue

        current_segment.append(char)

    # Add final segment if it exists
    final_segment = ''.join(current_segment).strip()
    if final_segment:
        segments.append(final_segment)

    return segments


def strip_sql_comments(sql_statement):
    return sqlparse.format(sql_statement, strip_comments=True).strip()


def split_sql_statements(sql):
    """Split a SQL string with multiple semicolon-separated statements.
    Correctly skips semicolons inside single-quoted, double-quoted, or backtick-quoted strings.
    Returns a list of non-empty statement strings (without trailing semicolons).
    """
    statements = []
    current = []
    in_quote = None  # None, "'", '"', or '`'
    i = 0
    while i < len(sql):
        ch = sql[i]
        if in_quote:
            current.append(ch)
            if ch == '\\':
                i += 1
                if i < len(sql):
                    current.append(sql[i])
            elif ch == in_quote:
                in_quote = None
        elif ch in ('"', "'", '`'):
            in_quote = ch
            current.append(ch)
        elif ch == ';':
            stmt = ''.join(current).strip()
            if stmt:
                statements.append(stmt)
            current = []
        else:
            current.append(ch)
        i += 1
    stmt = ''.join(current).strip()
    if stmt:
        statements.append(stmt)
    return statements


MYSQL_STRING_ESCAPES = {
    '0': '\0',
    'b': '\b',
    'n': '\n',
    'r': '\r',
    't': '\t',
    'Z': '\x1a',
}


def unescape_mysql_string(value: str) -> str:
    """Turn a MySQL string literal body into its actual value."""
    result = []
    i = 0
    while i < len(value):
        char = value[i]
        if char == '\\' and i + 1 < len(value):
            result.append(MYSQL_STRING_ESCAPES.get(value[i + 1], value[i + 1]))
            i += 2
            continue
        # MySQL doubles the quote character to escape it
        if char in ("'", '"') and i + 1 < len(value) and value[i + 1] == char:
            result.append(char)
            i += 2
            continue
        result.append(char)
        i += 1
    return ''.join(result)


MYSQL_INTEGER_RE = re.compile(r'^[+-]?\d+$')
MYSQL_NUMBER_RE = re.compile(r'^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$')

CH_INTEGER_TYPES = {
    'int8', 'int16', 'int32', 'int64', 'int128', 'int256',
    'uint8', 'uint16', 'uint32', 'uint64', 'uint128', 'uint256',
}
CH_FLOAT_TYPES = {'float32', 'float64'}


def _tokenize_default_parameters(text: str) -> list:
    """Split a column parameter string into tokens, keeping quoted literals,
    backtick identifiers and parenthesised groups as single tokens."""
    tokens = []
    i = 0
    length = len(text)
    while i < length:
        char = text[i]
        if char.isspace():
            i += 1
            continue
        if char in ("'", '"'):
            quote = char
            j = i + 1
            while j < length:
                current = text[j]
                if current == '\\':
                    j += 2
                    continue
                if current == quote:
                    if j + 1 < length and text[j + 1] == quote:
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            tokens.append(text[i:j])
            i = j
            continue
        if char == '`':
            j = i + 1
            while j < length and text[j] != '`':
                j += 1
            tokens.append(text[i:j + 1])
            i = j + 1
            continue
        if char == '(':
            depth = 0
            j = i
            while j < length:
                current = text[j]
                if current == '(':
                    depth += 1
                elif current == ')':
                    depth -= 1
                    if depth == 0:
                        j += 1
                        break
                j += 1
            tokens.append(text[i:j])
            i = j
            continue
        j = i
        while j < length and not text[j].isspace() and text[j] not in ("'", '"', '`', '(', ')'):
            j += 1
        if j == i:
            j += 1
        tokens.append(text[i:j])
        i = j
    return tokens


def _normalize_mysql_number(value: str, ch_type_lower: str) -> str:
    """Validate a numeric MySQL default against the target ClickHouse type.

    Returns the numeric literal to use as the ClickHouse default, or '' when
    the value does not fit the target numeric type.
    """
    value = value.strip()
    if ch_type_lower in CH_INTEGER_TYPES:
        if MYSQL_INTEGER_RE.match(value):
            return value
        return ''
    if ch_type_lower in CH_FLOAT_TYPES or ch_type_lower.startswith('decimal('):
        if MYSQL_NUMBER_RE.match(value):
            return value
        return ''
    return ''


CURRENT_TIMESTAMP_RE = re.compile(r'^current_timestamp(?:\((\d+)\))?$', re.IGNORECASE)


def _current_timestamp_precision(tokens, token_idx):
    """Return the fractional-seconds precision of the CURRENT_TIMESTAMP token
    at tokens[token_idx], or None when no explicit precision is given."""
    match = CURRENT_TIMESTAMP_RE.match(tokens[token_idx])
    if match is None:
        return None
    if match.group(1) is not None:
        return match.group(1)
    # 'CURRENT_TIMESTAMP' may be followed by a separate '(n)' token.
    if token_idx + 1 < len(tokens):
        lookahead = tokens[token_idx + 1]
        group = re.match(r'^\((\d+)\)$', lookahead)
        if group:
            return group.group(1)
    return None


def _render_current_timestamp_default(ch_type_lower: str, precision) -> str:
    """Render the ClickHouse default for a MySQL CURRENT_TIMESTAMP default.

    DateTime columns map to now(); DateTime64 columns map to now64(n) using
    the column scale. A bare DateTime64 (no explicit scale) is parsed by
    ClickHouse as DateTime64(3), so it maps to now64(3) to match.
    Returns '' for other types.
    """
    if ch_type_lower.startswith('datetime64'):
        scale = precision
        if scale is None:
            column_scale = re.match(r'^datetime64\((\d+)', ch_type_lower)
            if column_scale:
                scale = column_scale.group(1)
        if scale is not None:
            return f'now64({scale})'
        # Bare DateTime64: ClickHouse's parser defaults the scale to 3.
        return 'now64(3)'
    if ch_type_lower == 'datetime':
        return 'now()'
    return ''


def parse_mysql_default(field_parameters: str, clickhouse_type: str) -> str:
    """Extract a supported MySQL DEFAULT and render it for ClickHouse.

    Supported defaults:
      - literal constants: integers, decimals and string literals;
      - CURRENT_TIMESTAMP / CURRENT_TIMESTAMP(n), mapped to now()/now64(...)
        according to the target ClickHouse column type.

    Anything else (arbitrary expressions, NULL, bit/character-set literals)
    returns '' because it would make the two sides diverge or is implicit.

    Returns the ClickHouse default expression (without the leading DEFAULT
    keyword), or '' when there is no default or it is not supported.
    """
    tokens = _tokenize_default_parameters(field_parameters)
    default_idx = None
    for idx, token in enumerate(tokens):
        if token.lower() == 'default' and idx + 1 < len(tokens):
            default_idx = idx + 1
            break
    if default_idx is None:
        return ''
    default_token = tokens[default_idx]

    ch_type = clickhouse_type.strip()
    if ch_type.startswith('Nullable(') and ch_type.endswith(')'):
        ch_type = ch_type[len('Nullable('):-1].strip()
    ch_type_lower = ch_type.lower()

    is_numeric = (
        ch_type_lower in CH_INTEGER_TYPES
        or ch_type_lower in CH_FLOAT_TYPES
        or ch_type_lower.startswith('decimal(')
    )
    is_string = ch_type_lower == 'string' or ch_type_lower.startswith('fixedstring(')
    is_enum = ch_type_lower.startswith('enum')

    # CURRENT_TIMESTAMP / CURRENT_TIMESTAMP(n) -> now() / now64(...).
    if CURRENT_TIMESTAMP_RE.match(default_token):
        precision = _current_timestamp_precision(tokens, default_idx)
        return _render_current_timestamp_default(ch_type_lower, precision)

    # String literal default.
    if default_token[0] in ("'", '"'):
        value = unescape_mysql_string(default_token[1:-1])
        if is_string or is_enum:
            if is_enum:
                # convert_type lowercases ClickHouse enum value names.
                value = value.lower()
            return f"'{escape_clickhouse_string(value)}'"
        if is_numeric:
            return _normalize_mysql_number(value, ch_type_lower)
        return ''

    # NULL is the implicit default of a Nullable column, so it needs no clause.
    if default_token.lower() == 'null':
        return ''

    # Bare numeric literal.
    if MYSQL_NUMBER_RE.match(default_token):
        if is_numeric:
            return _normalize_mysql_number(default_token, ch_type_lower)
        if is_string:
            return f"'{escape_clickhouse_string(default_token)}'"
        return ''

    return ''


def _replace_default_in_parameters(parameters: str, new_default) -> str:
    """Replace the DEFAULT clause of a MySQL column parameter string.

    `new_default` is the raw MySQL token(s) of the new default (e.g. "99",
    "'abc'" or "CURRENT_TIMESTAMP"), or None to remove the DEFAULT clause
    (ALTER ... DROP DEFAULT). Everything else (NOT NULL, ON UPDATE ..., ...)
    is preserved as-is. The DEFAULT value is always a single token because
    `_tokenize_default_parameters` keeps quoted literals and parenthesised
    groups intact.
    """
    tokens = _tokenize_default_parameters(parameters)
    result = []
    skip_next = False
    for idx, token in enumerate(tokens):
        if skip_next:
            skip_next = False
            continue
        if token.lower() == 'default':
            if idx + 1 < len(tokens):
                skip_next = True
            continue
        result.append(token)
    if new_default:
        result.extend(['DEFAULT', new_default])
    return ' '.join(result)


def _is_identifier_char(char: str) -> bool:
    return char.isalnum() or char in '_$'


def _skip_quoted(text: str, start: int) -> int:
    """Return the index just past the quoted region starting at `start`."""
    quote = text[start]
    i = start + 1
    while i < len(text):
        char = text[i]
        if char == '\\':
            i += 2
            continue
        if char == quote:
            if i + 1 < len(text) and text[i + 1] == quote:
                i += 2  # doubled quote - escaped
                continue
            return i + 1
        i += 1
    return len(text)


def _read_comment_value(text: str, start: int):
    """
    Read the value of a COMMENT clause whose keyword ends at `start`.

    Returns (value, end_index), or (None, start) when the keyword is not
    followed by a quoted string (in which case it is not a COMMENT clause).
    """
    i = start
    while i < len(text) and text[i].isspace():
        i += 1
    if i < len(text) and text[i] == '=':
        i += 1
        while i < len(text) and text[i].isspace():
            i += 1
    if i >= len(text) or text[i] not in ("'", '"'):
        return None, start

    quote = text[i]
    body = []
    i += 1
    while i < len(text):
        char = text[i]
        if char == '\\' and i + 1 < len(text):
            body.append(char)
            body.append(text[i + 1])
            i += 2
            continue
        if char == quote:
            if i + 1 < len(text) and text[i + 1] == quote:
                body.append(char)
                body.append(char)
                i += 2
                continue
            i += 1
            break
        body.append(char)
        i += 1
    return unescape_mysql_string(''.join(body)), i


def extract_create_table_comments(create_statement: str):
    """
    Collect the COMMENT clauses of a raw MySQL CREATE TABLE statement.

    A COMMENT inside the column list belongs to the closest preceding
    identifier, which for a column definition is the column name; a COMMENT
    after the closing parenthesis is the table comment. Returns
    (column_comments, table_comment), where column_comments only holds the
    columns that actually have a comment.
    """
    column_comments = {}
    table_comment = ''
    depth = 0
    current_name = None
    i = 0
    length = len(create_statement)

    while i < length:
        char = create_statement[i]

        if char == '`':
            end = create_statement.find('`', i + 1)
            end = length if end == -1 else end
            if depth == 1 and current_name is None:
                current_name = create_statement[i + 1:end]
            i = end + 1
            continue

        if char in ("'", '"'):
            i = _skip_quoted(create_statement, i)
            continue

        if char == '(':
            depth += 1
            i += 1
            continue

        if char == ')':
            depth -= 1
            i += 1
            continue

        if char == ',':
            if depth == 1:
                current_name = None
            i += 1
            continue

        if (create_statement[i:i + 7].upper() == 'COMMENT'
                and (i == 0 or not _is_identifier_char(create_statement[i - 1]))
                and (i + 7 >= length or not _is_identifier_char(create_statement[i + 7]))):
            value, end = _read_comment_value(create_statement, i + 7)
            if value is not None:
                if depth == 0:
                    table_comment = value
                elif depth == 1 and current_name is not None:
                    column_comments[current_name] = value
                i = end
                continue

        # Remember the first token of a column definition so its COMMENT can be
        # attributed to it. Bare identifiers cover columns that were not
        # backtick quoted; index definitions set a name that simply never
        # matches a column.
        if depth == 1 and current_name is None and (char.isalpha() or char == '_'):
            end = i
            while end < length and _is_identifier_char(create_statement[end]):
                end += 1
            current_name = create_statement[i:end]
            i = end
            continue

        i += 1

    return column_comments, table_comment


def extract_comment(statement: str) -> str:
    """
    Return the value of the first COMMENT clause of a column definition, or ''.

    Used for ALTER TABLE, where each sub-query defines exactly one column, so
    there is no need to attribute the comment to a name.
    """
    i = 0
    length = len(statement)
    while i < length:
        char = statement[i]

        if char in ("'", '"'):
            i = _skip_quoted(statement, i)
            continue

        if char == '`':
            end = statement.find('`', i + 1)
            i = (length if end == -1 else end) + 1
            continue

        if (statement[i:i + 7].upper() == 'COMMENT'
                and (i == 0 or not _is_identifier_char(statement[i - 1]))
                and (i + 7 >= length or not _is_identifier_char(statement[i + 7]))):
            value, end = _read_comment_value(statement, i + 7)
            if value is not None:
                return value

        i += 1
    return ''


def convert_timestamp_to_datetime64(input_str, timezone='UTC'):

    # Define the regex pattern
    pattern = r'^timestamp(?:\((\d+)\))?$'

    # Attempt to match the pattern
    match = re.match(pattern, input_str.strip(), re.IGNORECASE)

    if match:
        # If a precision is provided, include it in the replacement
        precision = match.group(1)
        if precision is not None:
            # Only add timezone info if it's not UTC (to preserve original behavior)
            if timezone == 'UTC':
                return f'DateTime64({precision})'
            else:
                return f'DateTime64({precision}, \'{timezone}\')'
        else:
            # Only add timezone info if it's not UTC (to preserve original behavior)
            if timezone == 'UTC':
                return 'DateTime64'
            else:
                return f'DateTime64(3, \'{timezone}\')'
    else:
        raise ValueError(f"Invalid input string format: '{input_str}'")


class MysqlToClickhouseConverter:
    def __init__(self, db_replicator: 'DbReplicator' = None):  # noqa: F821
        self.db_replicator = db_replicator
        self.types_mapping = {}
        if self.db_replicator is not None:
            self.types_mapping = db_replicator.config.types_mapping

    def convert_type(self, mysql_type, parameters):
        is_unsigned = 'unsigned' in parameters.lower()

        result_type = self.types_mapping.get(mysql_type)
        if result_type is not None:
            return result_type

        if mysql_type == 'point':
            return 'Tuple(x Float32, y Float32)'

        if mysql_type == 'polygon':
            return 'Array(Tuple(x Float32, y Float32))'

        if mysql_type == 'multipolygon':
            return 'Array(Array(Tuple(x Float32, y Float32)))'

        if mysql_type == 'int':
            if is_unsigned:
                return 'UInt32'
            return 'Int32'
        if mysql_type == 'integer':
            if is_unsigned:
                return 'UInt32'
            return 'Int32'
        if mysql_type == 'bigint':
            if is_unsigned:
                return 'UInt64'
            return 'Int64'
        if mysql_type == 'double':
            return 'Float64'
        if mysql_type == 'real':
            return 'Float64'
        if mysql_type == 'float':
            return 'Float32'
        if mysql_type == 'date':
            return 'Date32'
        if mysql_type.startswith('bit'):
            return 'UInt64'
        if mysql_type == 'bool':
            return 'Int8'
        if 'smallint' in mysql_type:
            if is_unsigned:
                return 'UInt16'
            return 'Int16'
        if 'tinyint' in mysql_type:
            if is_unsigned:
                return 'UInt8'
            return 'Int8'
        if 'mediumint' in mysql_type:
            if is_unsigned:
                return 'UInt32'
            return 'Int32'
        if 'datetime' in mysql_type:
            return mysql_type.replace('datetime', 'DateTime64')
        if 'longtext' in mysql_type:
            return 'String'
        if 'varchar' in mysql_type:
            return 'String'
        if mysql_type.startswith('enum'):
            enum_values = parse_mysql_enum(mysql_type)
            ch_enum_values = []
            for idx, value_name in enumerate(enum_values):
                ch_enum_values.append(f"'{value_name.lower()}' = {idx+1}")
            ch_enum_values = ', '.join(ch_enum_values)
            if len(enum_values) <= 127:
                # Enum8('red' = 1, 'green' = 2, 'black' = 3)
                return f'Enum8({ch_enum_values})'
            else:
                # Enum16('red' = 1, 'green' = 2, 'black' = 3)
                return f'Enum16({ch_enum_values})'
        if 'text' in mysql_type:
            return 'String'
        if 'blob' in mysql_type:
            return 'String'
        if 'char' in mysql_type:
            return 'String'
        if 'json' in mysql_type:
            return 'String'
        # DECIMAL, DEC, FIXED and NUMERIC are synonyms in MySQL, so they share a
        # single parsing/mapping path. Aligned with MaterializedMySQL, all of them
        # are mapped to ClickHouse Decimal(p, s).
        if (
            mysql_type.startswith('decimal')
            or mysql_type.startswith('dec')
            or mysql_type.startswith('fixed')
            or mysql_type.startswith('numeric')
        ):
            decimal_match = re.match(
                r'^(?:decimal|dec|fixed|numeric)\s*(?:\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\))?$',
                mysql_type,
            )
            if not decimal_match:
                raise ValueError(f'Invalid decimal type definition: {mysql_type}')
            precision = int(decimal_match.group(1)) if decimal_match.group(1) else 10
            scale = int(decimal_match.group(2)) if decimal_match.group(2) else 0
            return f'Decimal({precision}, {scale})'
        if 'float' in mysql_type:
            return 'Float32'
        if 'double' in mysql_type:
            return 'Float64'
        if 'bigint' in mysql_type:
            if is_unsigned:
                return 'UInt64'
            return 'Int64'
        if 'integer' in mysql_type or 'int(' in mysql_type:
            if is_unsigned:
                return 'UInt32'
            return 'Int32'
        if 'real' in mysql_type:
            return 'Float64'
        if mysql_type.startswith('timestamp'):
            timezone = 'UTC'
            if self.db_replicator is not None:
                timezone = self.db_replicator.config.mysql_timezone
            return convert_timestamp_to_datetime64(mysql_type, timezone)
        if mysql_type.startswith('time'):
            return 'String'
        if 'varbinary' in mysql_type:
            return 'String'
        if 'binary' in mysql_type:
            return 'String'
        if 'set(' in mysql_type:
            return 'String'
        if mysql_type == 'year':
            return 'UInt16'  # MySQL YEAR type can store years from 1901 to 2155, UInt16 is sufficient
        raise Exception(f'unknown mysql type "{mysql_type}"')

    def convert_field_type(self, mysql_type, mysql_parameters):
        mysql_type = mysql_type.lower()
        mysql_parameters = mysql_parameters.lower()
        not_null = 'not null' in mysql_parameters
        clickhouse_type = self.convert_type(mysql_type, mysql_parameters)
        if 'Tuple' in clickhouse_type:
            not_null = True
        if not not_null:
            clickhouse_type = f'Nullable({clickhouse_type})'
        return clickhouse_type

    @staticmethod
    def strip_nullable_type(clickhouse_type: str) -> str:
        if clickhouse_type.startswith('Nullable(') and clickhouse_type.endswith(')'):
            return clickhouse_type[len('Nullable('):-1]
        return clickhouse_type

    def convert_table_structure(self, mysql_structure: TableStructure) -> TableStructure:
        clickhouse_structure = TableStructure()
        clickhouse_structure.table_name = mysql_structure.table_name
        clickhouse_structure.if_not_exists = mysql_structure.if_not_exists
        primary_keys = set(mysql_structure.primary_keys)
        for field in mysql_structure.fields:
            clickhouse_field_type = self.convert_field_type(field.field_type, field.parameters)
            # MySQL primary key columns are implicitly NOT NULL, but the raw
            # CREATE TABLE statement taken from the binlog does not always spell
            # that out (SHOW CREATE TABLE does). Force them to be non-nullable so
            # the ClickHouse ORDER BY / PARTITION BY keys never contain a Nullable
            # column, which ClickHouse rejects unless allow_nullable_key is enabled.
            if field.name in primary_keys:
                clickhouse_field_type = self.strip_nullable_type(clickhouse_field_type)
            clickhouse_structure.fields.append(TableField(
                name=field.name,
                field_type=clickhouse_field_type,
                comment=field.comment,
                default=parse_mysql_default(field.parameters, clickhouse_field_type),
            ))
        clickhouse_structure.primary_keys = mysql_structure.primary_keys
        clickhouse_structure.comment = mysql_structure.comment
        clickhouse_structure.preprocess()
        return clickhouse_structure

    def convert_records(
            self, mysql_records, mysql_structure: TableStructure, clickhouse_structure: TableStructure,
            only_primary: bool = False,
    ):
        mysql_field_types = [field.field_type for field in mysql_structure.fields]
        clickhouse_filed_types = [field.field_type for field in clickhouse_structure.fields]

        clickhouse_records = []
        for mysql_record in mysql_records:
            clickhouse_record = self.convert_record(
                mysql_record, mysql_field_types, clickhouse_filed_types, mysql_structure, only_primary,
            )
            clickhouse_records.append(clickhouse_record)
        return clickhouse_records

    def convert_record(
            self, mysql_record, mysql_field_types, clickhouse_field_types, mysql_structure: TableStructure,
            only_primary: bool,
    ):
        clickhouse_record = []
        for idx, mysql_field_value in enumerate(mysql_record):
            if only_primary and idx not in mysql_structure.primary_key_ids:
                clickhouse_record.append(mysql_field_value)
                continue

            clickhouse_field_value = mysql_field_value
            mysql_field_type = mysql_field_types[idx]
            clickhouse_field_type = clickhouse_field_types[idx]

            # Make naive date/time values aware using the configured
            # mysql_timezone. Realtime (binlog) rows carry naive datetimes, and
            # clickhouse-connect would otherwise compute the epoch from the local
            # timezone of the host process. That silently shifts every value by
            # the difference between the host timezone and mysql_timezone (e.g.
            # +8h when the replicator runs in a UTC container while MySQL and
            # ClickHouse are in Asia/Shanghai). Initial replication already
            # returns aware datetimes, which are left untouched.
            if (
                isinstance(clickhouse_field_value, datetime.datetime)
                and clickhouse_field_value.tzinfo is None
                and self.db_replicator is not None
                and (
                    mysql_field_type.startswith('datetime')
                    or mysql_field_type.startswith('timestamp')
                )
            ):
                clickhouse_field_value = clickhouse_field_value.replace(
                    tzinfo=zoneinfo.ZoneInfo(self.db_replicator.config.mysql_timezone),
                )

            if mysql_field_type.startswith('time') and 'String' in clickhouse_field_type:
                clickhouse_field_value = str(mysql_field_value)
            if mysql_field_type == 'json' and 'String' in clickhouse_field_type:
                if not isinstance(clickhouse_field_value, str):
                    clickhouse_field_value = json.dumps(convert_bytes(clickhouse_field_value))

            if mysql_field_type.startswith('point'):
                clickhouse_field_value = parse_mysql_point(clickhouse_field_value)

            if mysql_field_type.startswith('polygon'):
                clickhouse_field_value = parse_mysql_polygon(clickhouse_field_value)

            if mysql_field_type.startswith('multipolygon'):
                clickhouse_field_value = parse_mysql_multipolygon(clickhouse_field_value)

            if mysql_field_type.startswith('enum('):
                enum_values = mysql_structure.fields[idx].additional_data
                field_name = mysql_structure.fields[idx].name if idx < len(mysql_structure.fields) else "unknown"
                
                clickhouse_field_value = EnumConverter.convert_mysql_to_clickhouse_enum(
                    clickhouse_field_value,
                    enum_values,
                    field_name
                )

            # Handle MySQL YEAR type conversion
            if mysql_field_type == 'year' and clickhouse_field_value is not None:
                # MySQL YEAR type can store years from 1901 to 2155
                # Convert to integer if it's a string
                if isinstance(clickhouse_field_value, str):
                    clickhouse_field_value = int(clickhouse_field_value)
                # Ensure the value is within valid range
                if clickhouse_field_value < 1901:
                    clickhouse_field_value = 1901
                elif clickhouse_field_value > 2155:
                    clickhouse_field_value = 2155

            # Handle MySQL BIT type: convert the binlog bit-string (e.g. '101')
            # or the raw bytes returned during initial replication to an integer
            # so that it can be stored in a UInt64 column.
            if mysql_field_type.startswith('bit') and clickhouse_field_value is not None:
                if isinstance(clickhouse_field_value, (bytes, bytearray)):
                    clickhouse_field_value = int.from_bytes(clickhouse_field_value, 'big')
                elif isinstance(clickhouse_field_value, str):
                    clickhouse_field_value = int(clickhouse_field_value, 2)
                else:
                    clickhouse_field_value = int(clickhouse_field_value)

            if clickhouse_field_value is not None:
                if 'UUID' in clickhouse_field_type:
                    if len(clickhouse_field_value) == 36:
                        if isinstance(clickhouse_field_value, bytes):
                            clickhouse_field_value = clickhouse_field_value.decode('utf-8')
                        clickhouse_field_value = uuid.UUID(clickhouse_field_value).bytes

                if 'UInt16' in clickhouse_field_type and clickhouse_field_value < 0:
                    clickhouse_field_value = 65536 + clickhouse_field_value
                if 'UInt8' in clickhouse_field_type and clickhouse_field_value < 0:
                    clickhouse_field_value = 256 + clickhouse_field_value
                if 'mediumint' in mysql_field_type.lower() and clickhouse_field_value < 0:
                    clickhouse_field_value = 16777216 + clickhouse_field_value
                if 'UInt32' in clickhouse_field_type and clickhouse_field_value < 0:
                    clickhouse_field_value = 4294967296 + clickhouse_field_value
                if 'UInt64' in clickhouse_field_type and clickhouse_field_value < 0:
                    clickhouse_field_value = 18446744073709551616 + clickhouse_field_value

                if 'String' in clickhouse_field_type and (
                        'text' in mysql_field_type or 'char' in mysql_field_type
                ):
                    if isinstance(clickhouse_field_value, bytes):
                        charset = mysql_structure.charset_python or 'utf-8'
                        clickhouse_field_value = clickhouse_field_value.decode(charset)

                if 'set(' in mysql_field_type:
                    set_values = mysql_structure.fields[idx].additional_data
                    if isinstance(clickhouse_field_value, int):
                        bit_mask = clickhouse_field_value
                        clickhouse_field_value = [
                            val
                            for idx, val in enumerate(set_values)
                            if bit_mask & (1 << idx)
                        ]
                    elif isinstance(clickhouse_field_value, set):
                        clickhouse_field_value = [
                            v for v in set_values if v in clickhouse_field_value
                        ]
                    clickhouse_field_value = ','.join(clickhouse_field_value)
            else:
                # Handle NULL values for non-nullable ClickHouse columns
                # Convert NULL to appropriate default value based on ClickHouse type
                if 'Nullable' not in clickhouse_field_type:
                    clickhouse_field_value = self.__get_default_value_for_type_python(clickhouse_field_type)

            clickhouse_record.append(clickhouse_field_value)
        return tuple(clickhouse_record)

    def __basic_validate_query(self, mysql_query):
        mysql_query = mysql_query.strip()
        if mysql_query.endswith(';'):
            mysql_query = mysql_query[:-1]
        # Use split_sql_statements to correctly ignore semicolons inside quoted strings
        # (e.g. semicolons inside COMMENT '...' clauses are not statement separators)
        if len(split_sql_statements(mysql_query)) > 1:
            print(f'warning: multi-query statement detected, query: {mysql_query}')
            raise Exception('multi-query statement not supported')
        return mysql_query
    
    def get_db_and_table_name(self, token, db_name):
        if '.' in token:
            db_name, table_name = token.split('.')
        else:
            table_name = token
        db_name = strip_sql_name(db_name)
        table_name = strip_sql_name(table_name)

        if self.db_replicator:
            # If we're dealing with a relative table name (no DB prefix), we need to check
            # if the current db_name is already a target database name
            if '.' not in token and self.db_replicator.target_database == db_name:
                # This is a target database name, so for config matching we need to use the source database
                matches_config = (
                    self.db_replicator.config.is_database_matches(self.db_replicator.database)
                    and self.db_replicator.config.is_table_matches(table_name))
            else:
                # Normal case: check if source database and table match config
                matches_config = (
                    self.db_replicator.config.is_database_matches(db_name)
                    and self.db_replicator.config.is_table_matches(table_name))
            
            # Apply database mapping AFTER checking matches_config
            if db_name == self.db_replicator.database:
                db_name = self.db_replicator.target_database
        else:
            matches_config = True

        return db_name, table_name, matches_config

    def convert_alter_query(self, mysql_query, db_name):
        mysql_query = self.__basic_validate_query(mysql_query)

        tokens = mysql_query.split()
        if not tokens or tokens[0].lower() != 'alter':
            raise Exception('wrong query')

        table_token_idx = 1
        # MySQL allows ALTER [ONLINE | OFFLINE] [IGNORE] TABLE ...
        while (table_token_idx < len(tokens)
               and tokens[table_token_idx].lower() in ('online', 'offline', 'ignore')):
            table_token_idx += 1
        if table_token_idx >= len(tokens) or tokens[table_token_idx].lower() != 'table':
            # Non-table ALTER statements (ALTER USER, ALTER DATABASE, ALTER VIEW,
            # ALTER EVENT, ...) have no effect on table replication.
            logger.debug(f'ignoring non-table ALTER statement: {mysql_query}')
            return

        db_name, table_name, matches_config = self.get_db_and_table_name(
            tokens[table_token_idx + 1], db_name)

        if not matches_config:
            return

        subqueries = ' '.join(tokens[table_token_idx + 2:])
        subqueries = split_high_level(subqueries, ',')

        for subquery in subqueries:
            subquery = subquery.strip()
            if not subquery:
                continue
            # Read before splitting: a comment can contain spaces.
            comment = extract_comment(subquery)
            tokens = subquery.split()

            op_name = tokens[0].lower().split('=')[0]
            tokens = tokens[1:]

            if tokens and tokens[0].lower() == 'column':
                tokens = tokens[1:]

            if op_name == 'add':
                if tokens[0].lower() in ('constraint', 'index', 'foreign', 'unique', 'key'):
                    continue
                # Handle cases where keywords are combined with parentheses: INDEX(col), CONSTRAINT(name), etc.
                for keyword in ('constraint', 'index', 'foreign', 'unique', 'key'):
                    if tokens[0].lower().startswith(f'{keyword}('):
                        break
                else:
                    self.__convert_alter_table_add_column(db_name, table_name, tokens, comment)
                continue

            if op_name == 'drop':
                if tokens[0].lower() in ('constraint', 'index', 'foreign', 'unique', 'key'):
                    continue
                # Handle cases where keywords are combined with parentheses: INDEX(col), CONSTRAINT(name), etc.
                for keyword in ('constraint', 'index', 'foreign', 'unique', 'key'):
                    if tokens[0].lower().startswith(f'{keyword}('):
                        break
                else:
                    self.__convert_alter_table_drop_column(db_name, table_name, tokens)
                continue

            if op_name == 'modify':
                self.__convert_alter_table_modify_column(db_name, table_name, tokens, comment)
                continue

            if op_name == 'alter':
                # ALTER [COLUMN] col SET DEFAULT v / DROP DEFAULT
                self.__convert_alter_table_alter_column(db_name, table_name, tokens)
                continue

            if op_name == 'auto_increment':
                continue

            if op_name == 'convert':
                continue

            # ALTER TABLE may carry MySQL-only table options, e.g.
            # "ALGORITHM=INPLACE, LOCK=SHARED" as appended by tools like gh-ost.
            # They have no ClickHouse equivalent and are ignored.
            if op_name in ('algorithm', 'lock', 'force'):
                continue

            if op_name == 'change':
                self.__convert_alter_table_change_column(db_name, table_name, tokens, comment)
                continue
            
            if op_name == 'rename':
                # Ignore RENAME INDEX/KEY operations: ClickHouse doesn't mirror MySQL indexes.
                if tokens[0].lower() in ('index', 'key'):
                    continue

                # Handle RENAME COLUMN operation
                if tokens and tokens[0].lower() == 'column':
                    tokens = tokens[1:]  # Skip the COLUMN keyword
                self.__convert_alter_table_rename_column(db_name, table_name, tokens)
                continue

            raise Exception(f'operation {op_name} not implement, query: {subquery}, full query: {mysql_query}')

    @classmethod
    def _tokenize_alter_query(cls, sql_line):
        # We want to recognize tokens that may be:
        # 1. A backquoted identifier that can optionally be immediately followed by parentheses.
        # 2. A plain word (letters/digits/underscore) that may immediately be followed by a parenthesized argument list.
        # 3. A single-quoted or double-quoted string.
        # 4. Or, if nothing else, any non‐whitespace sequence.
        #
        # The order is important: for example, if a word is immediately followed by parentheses,
        # we want to grab it as a single token.
        token_pattern = re.compile(r'''
             (                           # start capture group for a token 
               `[^`]+`(?:\([^)]*\))?      |   # backquoted identifier w/ optional parentheses
               \w+(?:\([^)]*\))?          |   # a word with optional parentheses
               '(?:\\'|[^'])*'           |   # a single-quoted string
               "(?:\\"|[^"])*"           |   # a double-quoted string
               [^\s]+                      # fallback: any sequence of non-whitespace characters
             )
             ''', re.VERBOSE)
        tokens = token_pattern.findall(sql_line)

        # Now, split the column definition into:
        #   token0 = column name,
        #   token1 = data type (which might be multiple tokens, e.g. DOUBLE PRECISION, INT UNSIGNED,
        #            or a word+parentheses like VARCHAR(254) or NUMERIC(5, 2)),
        #   remaining tokens: the parameters such as DEFAULT, NOT, etc.
        #
        # We define a set of keywords that indicate the start of column options.
        constraint_keywords = {
            "DEFAULT", "NOT", "NULL", "AUTO_INCREMENT", "PRIMARY", "UNIQUE",
            "COMMENT", "COLLATE", "REFERENCES", "ON", "CHECK", "CONSTRAINT",
            "AFTER", "BEFORE", "GENERATED", "VIRTUAL", "STORED", "FIRST",
            "ALWAYS", "AS", "IDENTITY", "INVISIBLE", "PERSISTED",
        }

        if not tokens:
            return tokens
        # The first token is always the column name.
        column_name = tokens[0]

        # Now "merge" tokens after the column name that belong to the type.
        # (For many types the type is written as a single token already –
        #  e.g. "VARCHAR(254)" or "NUMERIC(5, 2)", but for types like
        #  "DOUBLE PRECISION" or "INT UNSIGNED" the .split() would produce two tokens.)
        type_tokens = []
        i = 1
        while i < len(tokens) and tokens[i].upper() not in constraint_keywords:
            type_tokens.append(tokens[i])
            i += 1
        merged_type = " ".join(type_tokens) if type_tokens else ""

        # The remaining tokens are passed through unchanged.
        param_tokens = tokens[i:]

        # Result: [column name, merged type, all the rest]
        if merged_type:
            return [column_name, merged_type] + param_tokens
        else:
            return [column_name] + param_tokens

    def __convert_alter_table_add_column(self, db_name, table_name, tokens, comment=''):
        tokens = self._tokenize_alter_query(' '.join(tokens))

        if len(tokens) < 2:
            raise Exception('wrong tokens count', tokens)

        column_after = None
        column_first = False
        if tokens[-2].lower() == 'after':
            column_after = strip_sql_name(tokens[-1])
            tokens = tokens[:-2]
            if len(tokens) < 2:
                raise Exception('wrong tokens count', tokens)
        elif tokens[-1].lower() == 'first':
            column_first = True

        column_name = strip_sql_name(tokens[0])
        column_type_mysql = tokens[1]
        # The comment is handled separately, so drop it here: leftover text like
        # `COMMENT 'not null here'` would otherwise be read as a NOT NULL marker.
        column_type_mysql_parameters = self._strip_comments(' '.join(tokens[2:]))

        column_type_ch = self.convert_field_type(column_type_mysql, column_type_mysql_parameters)
        column_default = parse_mysql_default(column_type_mysql_parameters, column_type_ch)

        # update table structure
        if self.db_replicator:
            table_structure = self.db_replicator.state.tables_structure[table_name]
            mysql_table_structure: TableStructure = table_structure[0]
            ch_table_structure: TableStructure = table_structure[1]

            # An ADD COLUMN event can be replayed while the column is already
            # present (e.g. a crash after ClickHouse applied it but before the
            # binlog position was persisted). Mirror it only into the structures
            # that are still missing it, and rely on the IF NOT EXISTS query
            # below to turn the replay into a no-op.
            mysql_field_missing = not mysql_table_structure.has_field(column_name)
            ch_field_missing = not ch_table_structure.has_field(column_name)

            if column_first:
                if mysql_field_missing:
                    mysql_table_structure.add_field_first(
                        TableField(name=column_name, field_type=column_type_mysql, comment=comment)
                    )

                if ch_field_missing:
                    ch_table_structure.add_field_first(
                        TableField(name=column_name, field_type=column_type_ch, comment=comment, default=column_default)
                    )
            else:
                if column_after is None:
                    column_after = strip_sql_name(mysql_table_structure.fields[-1].name)

                if mysql_field_missing:
                    mysql_table_structure.add_field_after(
                        TableField(name=column_name, field_type=column_type_mysql, comment=comment),
                        column_after,
                    )

                if ch_field_missing:
                    ch_table_structure.add_field_after(
                        TableField(name=column_name, field_type=column_type_ch, comment=comment, default=column_default),
                        column_after,
                    )

        target_table_name = self.db_replicator.get_target_table_name(table_name) if self.db_replicator else table_name
        on_cluster = self.db_replicator.clickhouse_api.get_on_cluster_clause() if self.db_replicator else ''
        query = (
            f'ALTER TABLE `{db_name}`.`{target_table_name}` {on_cluster} '
            f'ADD COLUMN IF NOT EXISTS `{column_name}` {column_type_ch}{default_clause(column_default)}{comment_clause(comment)}'
        )
        if column_first:
            query += ' FIRST'
        else:
            query += f' AFTER {column_after}'

        if self.db_replicator:
            self.db_replicator.clickhouse_api.execute_ddl_command(query)

    def __convert_alter_table_drop_column(self, db_name, table_name, tokens):
        if len(tokens) != 1:
            raise Exception('wrong tokens count', tokens)

        column_name = strip_sql_name(tokens[0])

        # update table structure
        if self.db_replicator:
            table_structure = self.db_replicator.state.tables_structure[table_name]
            mysql_table_structure: TableStructure = table_structure[0]
            ch_table_structure: TableStructure = table_structure[1]

            # A DROP COLUMN event can be replayed after the column is already gone.
            if mysql_table_structure.has_field(column_name):
                mysql_table_structure.remove_field(field_name=column_name)
            if ch_table_structure.has_field(column_name):
                ch_table_structure.remove_field(field_name=column_name)

        target_table_name = self.db_replicator.get_target_table_name(table_name) if self.db_replicator else table_name
        on_cluster = self.db_replicator.clickhouse_api.get_on_cluster_clause() if self.db_replicator else ''
        query = f'ALTER TABLE `{db_name}`.`{target_table_name}` {on_cluster} DROP COLUMN IF EXISTS {column_name}'
        if self.db_replicator:
            self.db_replicator.clickhouse_api.execute_ddl_command(query)

    def __convert_alter_table_alter_column(self, db_name, table_name, tokens):
        """Handle `ALTER [COLUMN] col SET DEFAULT v / DROP DEFAULT`.

        MySQL's ALTER COLUMN only changes the column default (no type change),
        so the existing ClickHouse column type is kept and only the DEFAULT
        clause is replaced. Any other ALTER COLUMN form (e.g. ALTER INDEX
        VISIBLE) has no ClickHouse equivalent and stays ignored.
        """
        tokens = list(tokens)
        if tokens and tokens[0].lower() == 'column':
            tokens = tokens[1:]

        if len(tokens) < 3:
            return
        sub_op = ' '.join(tokens[1:3]).lower()
        if sub_op == 'set default':
            raw_default = ' '.join(tokens[3:]).strip()
        elif sub_op == 'drop default':
            raw_default = None
        else:
            return

        if not self.db_replicator:
            return

        table_structure = self.db_replicator.state.tables_structure.get(table_name)
        if not table_structure:
            return
        mysql_table_structure: TableStructure = table_structure[0]
        ch_table_structure: TableStructure = table_structure[1]
        column_name = strip_sql_name(tokens[0])
        mysql_field = mysql_table_structure.get_field(column_name)
        ch_field = ch_table_structure.get_field(column_name)
        if mysql_field is None or ch_field is None:
            logger.warning(
                f'ignoring ALTER COLUMN SET/DROP DEFAULT for unknown column {table_name}.{column_name}')
            return

        # SET DEFAULT NULL means "implicit default" (NULL for a nullable
        # column), which a ClickHouse MODIFY without a DEFAULT clause gives.
        if raw_default is not None and raw_default.lower() != 'null':
            column_default = parse_mysql_default('DEFAULT ' + raw_default, ch_field.field_type)
            if not column_default:
                logger.warning(
                    f'cannot mirror MySQL default "{raw_default}" for column {table_name}.{column_name}: '
                    f'only literal constants and CURRENT_TIMESTAMP are supported, '
                    f'ClickHouse default left unchanged')
                return
        else:
            column_default = ''

        target_table_name = self.db_replicator.get_target_table_name(table_name)
        on_cluster = self.db_replicator.clickhouse_api.get_on_cluster_clause()
        if column_default:
            query = (
                f'ALTER TABLE `{db_name}`.`{target_table_name}` {on_cluster} '
                f'MODIFY COLUMN `{column_name}` {ch_field.field_type}'
                f' DEFAULT {column_default}{modify_comment_clause(ch_field.comment)}'
            )
            self.db_replicator.clickhouse_api.execute_ddl_command(query)
        else:
            # Cleared default (DROP DEFAULT / SET DEFAULT NULL): ClickHouse
            # keeps the old default when MODIFY COLUMN omits the DEFAULT
            # clause, so the removal is always stated explicitly. REMOVE
            # must directly follow the column name: newer ClickHouse rejects
            # any column properties (type, COMMENT) before REMOVE, and
            # MySQL's ALTER COLUMN never changes the comment anyway. A
            # removal on a column that has no default anymore (replay or
            # drift) is tolerated as already-applied, which also self-heals
            # a stale tracked default.
            query = (
                f'ALTER TABLE `{db_name}`.`{target_table_name}` {on_cluster} '
                f'MODIFY COLUMN `{column_name}` REMOVE DEFAULT'
            )
            self.db_replicator.clickhouse_api.execute_ddl_command(
                query, tolerated_errors=DEFAULT_REMOVAL_ALREADY_APPLIED_ERRORS,
            )

        mysql_table_structure.update_field(
            TableField(
                name=column_name,
                field_type=mysql_field.field_type,
                parameters=_replace_default_in_parameters(mysql_field.parameters, raw_default),
                comment=mysql_field.comment,
            ),
        )
        ch_table_structure.update_field(
            TableField(
                name=column_name,
                field_type=ch_field.field_type,
                comment=ch_field.comment,
                default=column_default,
            ),
        )

    def __convert_alter_table_modify_column(self, db_name, table_name, tokens, comment=''):
        if len(tokens) < 2:
            raise Exception('wrong tokens count', tokens)

        column_name = strip_sql_name(tokens[0])
        column_type_mysql = tokens[1]
        # The comment is handled separately, so drop it here: leftover text like
        # `COMMENT 'not null here'` would otherwise be read as a NOT NULL marker.
        column_type_mysql_parameters = self._strip_comments(' '.join(tokens[2:]))

        column_type_ch = self.convert_field_type(column_type_mysql, column_type_mysql_parameters)
        column_default = parse_mysql_default(column_type_mysql_parameters, column_type_ch)

        # update table structure
        if self.db_replicator:
            table_structure = self.db_replicator.state.tables_structure[table_name]
            mysql_table_structure: TableStructure = table_structure[0]
            ch_table_structure: TableStructure = table_structure[1]
            target_table_name = self.db_replicator.get_target_table_name(table_name)
            on_cluster = self.db_replicator.clickhouse_api.get_on_cluster_clause()

            # read before the state update below: it replaces the field object
            current_field = ch_table_structure.get_field(column_name)

            mysql_table_structure.update_field(
                TableField(name=column_name, field_type=column_type_mysql,
                           parameters=column_type_mysql_parameters, comment=comment),
            )

            ch_table_structure.update_field(
                TableField(name=column_name, field_type=column_type_ch, comment=comment, default=column_default),
            )

            # Without an explicit DEFAULT, MySQL resets the column default to
            # the implicit value, but ClickHouse keeps the old default unless
            # told to remove it.
            column_default_final = column_default
            if (
                not column_default_final
                and current_field is not None
                and current_field.field_type.startswith('Nullable(')
                and not column_type_ch.startswith('Nullable(')
            ):
                # Nullable -> non-nullable conversion: the mutation backfills
                # the old NULLs, which requires an explicit default.
                column_default_final = self.__get_default_value_for_type(column_type_ch)

            query_prefix = (
                f'ALTER TABLE `{db_name}`.`{target_table_name}` {on_cluster} '
                f'MODIFY COLUMN `{column_name}` {column_type_ch}'
            )
            if column_default_final:
                self.db_replicator.clickhouse_api.execute_ddl_command(
                    f'{query_prefix} DEFAULT {column_default_final}{modify_comment_clause(comment)}'
                )
            elif current_field is not None and current_field.default:
                # REMOVE must directly follow the column name: newer
                # ClickHouse rejects any column properties (type, COMMENT)
                # before REMOVE. Remove the default first so the old default
                # expression is not carried over (and converted) when the
                # type changes, then apply the type/comment change.
                self.db_replicator.clickhouse_api.execute_ddl_command(
                    f'ALTER TABLE `{db_name}`.`{target_table_name}` {on_cluster} '
                    f'MODIFY COLUMN `{column_name}` REMOVE DEFAULT',
                    tolerated_errors=DEFAULT_REMOVAL_ALREADY_APPLIED_ERRORS,
                )
                self.db_replicator.clickhouse_api.execute_ddl_command(
                    f'{query_prefix}{modify_comment_clause(comment)}'
                )
            else:
                self.db_replicator.clickhouse_api.execute_ddl_command(
                    f'{query_prefix}{modify_comment_clause(comment)}'
                )

    def __get_default_value_for_type(self, ch_type: str) -> str:
        """Get appropriate default value for ClickHouse type when converting from nullable to non-nullable"""
        ch_type_lower = ch_type.lower().strip()
        
        # Handle numeric types
        if ch_type_lower in ['int8', 'int16', 'int32', 'int64', 'int128', 'int256']:
            return '0'
        if ch_type_lower in ['uint8', 'uint16', 'uint32', 'uint64', 'uint128', 'uint256']:
            return '0'
        if ch_type_lower in ['float32', 'float64']:
            return '0.0'
        if ch_type_lower.startswith('decimal'):
            return '0'
            
        # Handle string types
        if ch_type_lower in ['string', 'fixedstring']:
            return "''"
            
        # Handle date/time types
        if ch_type_lower == 'date':
            return "'1970-01-01'"
        if ch_type_lower.startswith('datetime'):
            return "'1970-01-01 00:00:00'"
        if ch_type_lower.startswith('date32'):
            return "'1970-01-01'"
            
        # Handle UUID
        if ch_type_lower == 'uuid':
            return "'00000000-0000-0000-0000-000000000000'"
            
        # Handle IP addresses
        if ch_type_lower == 'ipv4':
            return "'0.0.0.0'"
        if ch_type_lower == 'ipv6':
            return "'::'"
            
        # Handle boolean
        if ch_type_lower == 'bool':
            return 'false'
            
        # For complex types like Array, Tuple, etc., use empty/default values
        if ch_type_lower.startswith('array'):
            return '[]'
        if ch_type_lower.startswith('tuple'):
            return '()'
        if ch_type_lower.startswith('map'):
            return '{}'
            
        # For enum types, try to get the first value
        if ch_type_lower.startswith('enum'):
            # Extract first enum value - format is Enum8('value1'=1, 'value2'=2) or similar
            match = re.search(r"Enum\d+\('([^']+)'", ch_type)
            if match:
                return f"'{match.group(1)}'"
            return "''"
            
        # Default fallback
        return "''"

    def __get_default_value_for_type_python(self, ch_type: str):
        """Get appropriate default value as Python native type for ClickHouse type"""
        ch_type_lower = ch_type.lower().strip()
        
        # Handle numeric types - return actual Python int/float
        if ch_type_lower in ['int8', 'int16', 'int32', 'int64', 'int128', 'int256']:
            return 0
        if ch_type_lower in ['uint8', 'uint16', 'uint32', 'uint64', 'uint128', 'uint256']:
            return 0
        if ch_type_lower in ['float32', 'float64']:
            return 0.0
        if ch_type_lower.startswith('decimal'):
            return 0
            
        # Handle string types
        if ch_type_lower in ['string', 'fixedstring']:
            return ''
            
        # Handle date/time types - return datetime objects
        if ch_type_lower == 'date':
            return datetime.date(1970, 1, 1)
        if ch_type_lower.startswith('datetime'):
            return datetime.datetime(1970, 1, 1, 0, 0, 0)
        if ch_type_lower.startswith('date32'):
            return datetime.date(1970, 1, 1)
            
        # Handle UUID
        if ch_type_lower == 'uuid':
            return '00000000-0000-0000-0000-000000000000'
            
        # Handle IP addresses
        if ch_type_lower == 'ipv4':
            return '0.0.0.0'
        if ch_type_lower == 'ipv6':
            return '::'
            
        # Handle boolean
        if ch_type_lower == 'bool':
            return False
            
        # For complex types like Array, Tuple, etc., use empty/default values
        if ch_type_lower.startswith('array'):
            return []
        if ch_type_lower.startswith('tuple'):
            return ()
        if ch_type_lower.startswith('map'):
            return {}
            
        # For enum types, try to get first value
        if ch_type_lower.startswith('enum'):
            # Extract first enum value - format is Enum8('value1'=1, 'value2'=2) or similar
            match = re.search(r"Enum\d+\('([^']+)'", ch_type)
            if match:
                return match.group(1)
            return ''
            
        # Default fallback
        return ''

    def __convert_alter_table_change_column(self, db_name, table_name, tokens, comment=''):
        if len(tokens) < 3:
            raise Exception('wrong tokens count', tokens)

        column_name = strip_sql_name(tokens[0])
        new_column_name = strip_sql_name(tokens[1])
        column_type_mysql = tokens[2]
        column_type_mysql_parameters = self._strip_comments(' '.join(tokens[3:]))

        column_type_ch = self.convert_field_type(column_type_mysql, column_type_mysql_parameters)
        column_default = parse_mysql_default(column_type_mysql_parameters, column_type_ch)

        # update table structure
        if self.db_replicator:
            table_structure = self.db_replicator.state.tables_structure[table_name]
            mysql_table_structure: TableStructure = table_structure[0]
            ch_table_structure: TableStructure = table_structure[1]

            current_field = ch_table_structure.get_field(column_name)
            current_column_type_ch = current_field.field_type
            target_table_name = self.db_replicator.get_target_table_name(table_name)
            on_cluster = self.db_replicator.clickhouse_api.get_on_cluster_clause()

            # CHANGE COLUMN redefines the column, so a comment-only or
            # default-only change has to be pushed through even when the type
            # is unchanged.
            if (current_column_type_ch != column_type_ch
                    or current_field.comment != comment
                    or current_field.default != column_default):

                mysql_table_structure.update_field(
                    TableField(name=column_name, field_type=column_type_mysql,
                               parameters=column_type_mysql_parameters, comment=comment),
                )

                ch_table_structure.update_field(
                    TableField(name=column_name, field_type=column_type_ch, comment=comment, default=column_default),
                )

                # CHANGE COLUMN redefines the column: without an explicit
                # DEFAULT, MySQL resets the default to the implicit value, but
                # ClickHouse keeps the old default unless told to remove it.
                column_default_final = column_default
                if (
                    not column_default_final
                    and current_column_type_ch.startswith('Nullable(')
                    and not column_type_ch.startswith('Nullable(')
                ):
                    # Nullable -> non-nullable conversion: the mutation
                    # backfills the old NULLs, which requires a default.
                    column_default_final = self.__get_default_value_for_type(column_type_ch)

                query_prefix = (
                    f'ALTER TABLE `{db_name}`.`{target_table_name}` {on_cluster} '
                    f'MODIFY COLUMN {column_name} {column_type_ch}'
                )
                if column_default_final:
                    self.db_replicator.clickhouse_api.execute_ddl_command(
                        f'{query_prefix} DEFAULT {column_default_final}{modify_comment_clause(comment)}'
                    )
                elif current_field.default:
                    # REMOVE must directly follow the column name: newer
                    # ClickHouse rejects any column properties (type, COMMENT)
                    # before REMOVE. Remove the default first so the old default
                    # expression is not carried over (and converted) when the
                    # type changes, then apply the type/comment change.
                    self.db_replicator.clickhouse_api.execute_ddl_command(
                        f'ALTER TABLE `{db_name}`.`{target_table_name}` {on_cluster} '
                        f'MODIFY COLUMN {column_name} REMOVE DEFAULT',
                        tolerated_errors=DEFAULT_REMOVAL_ALREADY_APPLIED_ERRORS,
                    )
                    self.db_replicator.clickhouse_api.execute_ddl_command(
                        f'{query_prefix}{modify_comment_clause(comment)}'
                    )
                else:
                    self.db_replicator.clickhouse_api.execute_ddl_command(
                        f'{query_prefix}{modify_comment_clause(comment)}'
                    )

            if column_name != new_column_name:
                curr_field_mysql = mysql_table_structure.get_field(column_name)
                curr_field_clickhouse = ch_table_structure.get_field(column_name)

                curr_field_mysql.name = new_column_name
                curr_field_clickhouse.name = new_column_name

                query = f'ALTER TABLE `{db_name}`.`{target_table_name}` {on_cluster} RENAME COLUMN {column_name} TO {new_column_name}'
                self.db_replicator.clickhouse_api.execute_ddl_command(query)

    def __convert_alter_table_rename_column(self, db_name, table_name, tokens):
        """
        Handle the RENAME COLUMN syntax of ALTER TABLE statements.
        Example: RENAME COLUMN old_name TO new_name
        """
        if len(tokens) < 3:
            raise Exception('wrong tokens count for RENAME COLUMN', tokens)
        
        # Extract old and new column names
        old_column_name = strip_sql_name(tokens[0])
        
        # Check if the second token is "TO" (standard syntax)
        if tokens[1].lower() != 'to':
            raise Exception('expected TO keyword in RENAME COLUMN syntax', tokens)
        
        new_column_name = strip_sql_name(tokens[2])
        
        # Update table structure
        if self.db_replicator:
            if table_name in self.db_replicator.state.tables_structure:
                table_structure = self.db_replicator.state.tables_structure[table_name]
                mysql_table_structure: TableStructure = table_structure[0]
                ch_table_structure: TableStructure = table_structure[1]
                
                # Update field name in MySQL structure
                mysql_field = mysql_table_structure.get_field(old_column_name)
                if mysql_field:
                    mysql_field.name = new_column_name
                else:
                    raise Exception(f'Column {old_column_name} not found in MySQL structure')
                
                # Update field name in ClickHouse structure
                ch_field = ch_table_structure.get_field(old_column_name)
                if ch_field:
                    ch_field.name = new_column_name
                else:
                    raise Exception(f'Column {old_column_name} not found in ClickHouse structure')
                
                # Preprocess to update primary key IDs if the renamed column is part of the primary key
                mysql_table_structure.preprocess()
                ch_table_structure.preprocess()
            
        # Execute the RENAME COLUMN command in ClickHouse
        target_table_name = self.db_replicator.get_target_table_name(table_name) if self.db_replicator else table_name
        on_cluster = self.db_replicator.clickhouse_api.get_on_cluster_clause() if self.db_replicator else ''
        query = f'ALTER TABLE `{db_name}`.`{target_table_name}` {on_cluster} RENAME COLUMN `{old_column_name}` TO `{new_column_name}`'
        if self.db_replicator:
            self.db_replicator.clickhouse_api.execute_ddl_command(query)

    def _handle_create_table_like(self, create_statement, source_table_name, target_table_name, is_query_api=True):
        """
        Helper method to handle CREATE TABLE LIKE statements.
        
        Args:
            create_statement: The original CREATE TABLE LIKE statement
            source_table_name: Name of the source table being copied
            target_table_name: Name of the new table being created
            is_query_api: If True, returns both MySQL and CH structures; if False, returns only MySQL structure
            
        Returns:
            Either (mysql_structure, ch_structure) if is_query_api=True, or just mysql_structure otherwise
        """
        # Try to get the actual structure from the existing table structures first
        if (hasattr(self, 'db_replicator') and 
            self.db_replicator is not None and 
            hasattr(self.db_replicator, 'state') and
            hasattr(self.db_replicator.state, 'tables_structure')):
            
            # Check if the source table structure is already in our state
            if source_table_name in self.db_replicator.state.tables_structure:
                # Get the existing structure
                source_mysql_structure, source_ch_structure = self.db_replicator.state.tables_structure[source_table_name]
                
                # Create a new structure with the target table name
                new_mysql_structure = copy.deepcopy(source_mysql_structure)
                new_mysql_structure.table_name = target_table_name
                
                # Convert to ClickHouse structure 
                new_ch_structure = copy.deepcopy(source_ch_structure)
                new_ch_structure.table_name = target_table_name
                
                return (new_mysql_structure, new_ch_structure) if is_query_api else new_mysql_structure
        
        mysql_api = None
        mysql_api_was_provided = False
        
        if (hasattr(self, 'db_replicator') and 
            self.db_replicator is not None and 
            hasattr(self.db_replicator, 'mysql_api') and 
            self.db_replicator.mysql_api is not None):
            mysql_api = self.db_replicator.mysql_api
            mysql_api_was_provided = True
        elif (hasattr(self, 'db_replicator') and 
              self.db_replicator is not None and 
              hasattr(self.db_replicator, 'config') and 
              hasattr(self.db_replicator, 'database')):
            mysql_api = MySQLApi(
                database=self.db_replicator.database,
                mysql_settings=self.db_replicator.config.mysql,
                mysql_timezone=self.db_replicator.config.mysql_timezone,
            )
        
        if mysql_api is not None:
            try:
                # Get the CREATE statement for the source table
                source_create_statement = mysql_api.get_table_create_statement(source_table_name)
                
                # Parse the source table structure
                source_structure = self.parse_mysql_table_structure(source_create_statement)
                
                # Copy the structure but keep the new table name
                mysql_structure = copy.deepcopy(source_structure)
                mysql_structure.table_name = target_table_name
                
                if is_query_api:
                    # Convert to ClickHouse structure
                    ch_structure = self.convert_table_structure(mysql_structure)
                    return mysql_structure, ch_structure
                else:
                    return mysql_structure
                    
            except Exception as e:
                error_msg = f"Could not get source table structure for LIKE statement: {str(e)}"
                print(f"Error: {error_msg}")
                raise Exception(error_msg, create_statement)
            finally:
                if not mysql_api_was_provided:
                    mysql_api.close()
        
        # If we got here, we couldn't determine the structure
        raise Exception(f"Could not determine structure for source table '{source_table_name}' in LIKE statement", create_statement)

    def parse_create_table_query(self, mysql_query) -> tuple[TableStructure, TableStructure]:
        # Special handling for CREATE TABLE LIKE statements
        if 'LIKE' in mysql_query.upper():
            # Check if this is a CREATE TABLE LIKE statement using regex
            create_like_pattern = r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`"]?([^`"\s]+)[`"]?\s+LIKE\s+[`"]?([^`"\s]+)[`"]?'
            match = re.search(create_like_pattern, mysql_query, re.IGNORECASE)
            
            if match:
                # This is a CREATE TABLE LIKE statement
                new_table_name = match.group(1).strip('`"')
                source_table_name = match.group(2).strip('`"')
                
                # Use the common helper method to handle the LIKE statement
                return self._handle_create_table_like(mysql_query, source_table_name, new_table_name, True)

        # Regular parsing for non-LIKE statements
        mysql_table_structure = self.parse_mysql_table_structure(mysql_query)
        ch_table_structure = self.convert_table_structure(mysql_table_structure)
        return mysql_table_structure, ch_table_structure

    def convert_drop_table_query(self, mysql_query):
        raise Exception('not implement')

    def _strip_comments(self, create_statement):
        """
        Strip COMMENT clauses from CREATE TABLE statements.
        Handles MySQL-style quote escaping where quotes are doubled ('' or "").
        
        This function properly parses SQL syntax to distinguish between:
        - COMMENT clauses (which should be removed)
        - String literals containing "COMMENT" (which should be preserved)
        - Identifiers containing "comment" (which should be preserved)
        """
        result = []
        i = 0
        
        while i < len(create_statement):
            char = create_statement[i]
            
            # Handle string literals (single quotes)
            if char == "'":
                result.append(char)
                i += 1
                # Copy the entire string literal, handling escaped quotes
                while i < len(create_statement):
                    char = create_statement[i]
                    result.append(char)
                    if char == "'":
                        # Check if this is an escaped quote (doubled)
                        if i + 1 < len(create_statement) and create_statement[i + 1] == "'":
                            i += 1  # Skip to the second quote
                            result.append(create_statement[i])  # Add the second quote
                        else:
                            i += 1  # End of string literal
                            break
                    i += 1
                continue
            
            # Handle string literals (double quotes)
            if char == '"':
                result.append(char)
                i += 1
                # Copy the entire string literal, handling escaped quotes
                while i < len(create_statement):
                    char = create_statement[i]
                    result.append(char)
                    if char == '"':
                        # Check if this is an escaped quote (doubled)
                        if i + 1 < len(create_statement) and create_statement[i + 1] == '"':
                            i += 1  # Skip to the second quote
                            result.append(create_statement[i])  # Add the second quote
                        else:
                            i += 1  # End of string literal
                            break
                    i += 1
                continue
            
            # Handle backtick-quoted identifiers
            if char == '`':
                result.append(char)
                i += 1
                # Copy the entire identifier
                while i < len(create_statement):
                    char = create_statement[i]
                    result.append(char)
                    if char == '`':
                        i += 1  # End of identifier
                        break
                    i += 1
                continue
            
            # Look for COMMENT keyword (case insensitive) outside of quotes
            if (i + 7 <= len(create_statement) and 
                create_statement[i:i+7].upper() == 'COMMENT' and
                (i == 0 or not create_statement[i-1].isalnum()) and
                (i + 7 >= len(create_statement) or not create_statement[i+7].isalnum())):
                
                # This looks like a COMMENT keyword, but we need to verify it's actually
                # a COMMENT clause and not just an identifier that happens to be "comment"
                
                # Skip COMMENT keyword
                j = i + 7
                
                # Skip whitespace and optional '='
                while j < len(create_statement) and create_statement[j].isspace():
                    j += 1
                if j < len(create_statement) and create_statement[j] == '=':
                    j += 1
                    while j < len(create_statement) and create_statement[j].isspace():
                        j += 1
                
                # Check if this is followed by a quoted string (indicating a COMMENT clause)
                if j < len(create_statement) and create_statement[j] in ('"', "'"):
                    # This is a COMMENT clause - skip it entirely
                    quote_char = create_statement[j]
                    j += 1  # Skip opening quote
                    
                    # Find the closing quote, handling escaped quotes
                    while j < len(create_statement):
                        if create_statement[j] == quote_char:
                            # Check if this is an escaped quote (doubled)
                            if j + 1 < len(create_statement) and create_statement[j + 1] == quote_char:
                                j += 2  # Skip both quotes
                            else:
                                j += 1  # Skip closing quote
                                break
                        else:
                            j += 1
                    
                    # Skip the entire COMMENT clause
                    i = j
                    continue
                else:
                    # This is not a COMMENT clause (no quoted string follows)
                    # Treat it as a regular identifier
                    result.append(char)
                    i += 1
                    continue
            
            # Regular character - just copy it
            result.append(char)
            i += 1
        
        return ''.join(result)

    def parse_mysql_table_structure(self, create_statement, required_table_name=None):
        # Comments have to be collected before they are stripped, since they may
        # contain characters (commas above all) that would otherwise break the
        # statement into the wrong columns.
        column_comments, table_comment = extract_create_table_comments(create_statement)
        create_statement = self._strip_comments(create_statement)

        structure = TableStructure()
        structure.comment = table_comment

        tokens = sqlparse.parse(create_statement.replace('\n', ' ').strip())[0].tokens
        tokens = [t for t in tokens if not t.is_whitespace and not t.is_newline]

        # remove "IF NOT EXISTS"
        if (len(tokens) > 5 and
                tokens[0].normalized.upper() == 'CREATE' and
                tokens[1].normalized.upper() == 'TABLE' and
                tokens[2].normalized.upper() == 'IF' and
                tokens[3].normalized.upper() == 'NOT' and
                tokens[4].normalized.upper() == 'EXISTS'):
            del tokens[2:5]  # Remove the 'IF', 'NOT', 'EXISTS' tokens
            structure.if_not_exists = True

        if tokens[0].ttype != sqlparse.tokens.DDL:
            raise Exception('wrong create statement', create_statement)
        if tokens[0].normalized.lower() != 'create':
            raise Exception('wrong create statement', create_statement)
        if tokens[1].ttype != sqlparse.tokens.Keyword:
            raise Exception('wrong create statement', create_statement)

        if not isinstance(tokens[2], sqlparse.sql.Identifier):
            raise Exception('wrong create statement', create_statement)

        # get_real_name() returns the table name if the token is in the
        # style `<dbname>.<tablename>`
        structure.table_name = strip_sql_name(tokens[2].get_real_name())

        # Handle CREATE TABLE ... LIKE statements
        if len(tokens) > 4 and tokens[3].normalized.upper() == 'LIKE':
            # Extract the source table name
            if not isinstance(tokens[4], sqlparse.sql.Identifier):
                raise Exception('wrong create statement', create_statement)
            
            source_table_name = strip_sql_name(tokens[4].get_real_name())
            target_table_name = strip_sql_name(tokens[2].get_real_name())
            
            # Use the common helper method to handle the LIKE statement
            return self._handle_create_table_like(create_statement, source_table_name, target_table_name, False)

        if not isinstance(tokens[3], sqlparse.sql.Parenthesis):
            raise Exception('wrong create statement', create_statement)

        #print(' --- processing statement:\n', create_statement, '\n')

        inner_tokens = tokens[3].tokens
        inner_tokens = ''.join([str(t) for t in inner_tokens[1:-1]]).strip()
        inner_tokens = split_high_level(inner_tokens, ',')

        prev_token = ''
        prev_prev_token = ''
        for line in tokens[4:]:
            curr_token = line.value
            if prev_token == '=' and prev_prev_token.lower() == 'charset':
                # sqlparse may merge an unrecognized following option into the
                # value token (e.g. "utf8 ROW_FORMAT"), so keep only the charset.
                structure.charset = curr_token.split()[0].lower()
            prev_prev_token = prev_token
            prev_token = curr_token

        structure.charset_python = 'utf-8'

        if structure.charset:
            structure.charset_python = CHARSET_MYSQL_TO_PYTHON[structure.charset]

        prev_line = ''
        for line in inner_tokens:
            line = prev_line + line
            q_count = line.count('`')
            if q_count % 2 == 1:
                prev_line = line
                continue
            prev_line = ''

            if line.lower().startswith('unique key'):
                continue
            if line.lower().startswith('key'):
                continue
            if line.lower().startswith('constraint'):
                continue
            if line.lower().startswith('fulltext'):
                continue
            if line.lower().startswith('spatial'):
                continue
            # Handle unnamed UNIQUE constraints like "UNIQUE (uuid)" or "UNIQUE(uuid)"
            # This must be checked after other unique key checks to avoid false positives
            # We check if "unique" is followed by optional whitespace and then "("
            # This distinguishes constraints from a field named "unique" (which would be "unique VARCHAR(...)")
            line_lower = line.strip().lower()
            if line_lower.startswith('unique') and len(line_lower) > 6:
                # Check if next non-space character after "unique" is "("
                remaining = line_lower[6:].lstrip()
                if remaining.startswith('('):
                    continue
            if line.lower().startswith('primary key'):
                # Define identifier to match column names, handling backticks and unquoted names
                identifier = (Suppress('`') + Word(alphas + alphanums + '_') + Suppress('`')) | Word(
                    alphas + alphanums + '_')

                # Build the parsing pattern
                pattern = CaselessKeyword('PRIMARY') + CaselessKeyword('KEY') + Suppress('(') + delimitedList(
                    identifier)('column_names') + Suppress(')')

                # Parse the line
                result = pattern.parseString(line)

                # Extract and process the primary key column names
                primary_keys = [strip_sql_name(name) for name in result['column_names']]

                structure.primary_keys = primary_keys

                continue

            line = line.strip()
            # print(" === processing line", line)

            if line.startswith('`'):
                end_pos = line.find('`', 1)
                field_name = line[1:end_pos]
                line = line[end_pos + 1 :].strip()
                # Use our new enum parsing utilities
                field_name, field_type, field_parameters = parse_enum_or_set_field(line, field_name, is_backtick_quoted=True)
            else:
                definition = line.split(' ')
                field_name = strip_sql_name(definition[0])
                # Use our new enum parsing utilities
                field_name, field_type, field_parameters = parse_enum_or_set_field(line, field_name, is_backtick_quoted=False)

            # Extract additional data for enum and set types
            additional_data = extract_enum_or_set_values(field_type, from_parser_func=parse_mysql_enum)

            structure.fields.append(TableField(
                name=field_name,
                field_type=field_type,
                parameters=field_parameters,
                additional_data=additional_data,
                comment=column_comments.get(field_name, ''),
            ))
            #print(' ---- params:', field_parameters)


        if not structure.primary_keys:
            for field in structure.fields:
                if 'primary key' in field.parameters.lower():
                    structure.primary_keys.append(field.name)

        if not structure.primary_keys:
            if structure.has_field('id'):
                structure.primary_keys = ['id']

        if not structure.primary_keys:
            raise Exception(f'No primary key for table {structure.table_name}, {create_statement}')

        structure.preprocess()
        return structure