"""Excel template and bounded worksheet reader for the point import API."""
import csv
from datetime import time
from io import BytesIO, StringIO
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from defusedxml.common import DefusedXmlException
from fastapi import HTTPException
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.worksheet.datavalidation import DataValidation

SHEET_NAME = "摄像头点位"
RULE_SEPARATOR = " · "
MIME_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def template(columns, required, suffix, defaults, rules, max_rows):
    book = Workbook()
    sheet = book.active
    sheet.title = SHEET_NAME
    sheet.freeze_panes = "A2"
    sheet.row_dimensions[1].height = 30
    for index, (label, key) in enumerate(columns, 1):
        heading = "AI 巡检规则" if key == "rule_code" else label
        mandatory = label in required
        cell = sheet.cell(1, index, heading + suffix if mandatory else heading)
        cell.fill = PatternFill("solid", fgColor="16544B" if mandatory else "E5EEEC")
        cell.font = Font(name="Microsoft YaHei", bold=True, size=10, color="FFFFFF" if mandatory else "20413C")
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        column = sheet.column_dimensions[get_column_letter(index)]
        column.width = 48 if key in ("rule_code", "detect_region") else 25
        column.number_format = "@"
        value = defaults.get(key)
        if value:
            entry = sheet.cell(2, index, value)
            entry.data_type = "s"
    options = []
    for rule in rules:
        code = rule["rule_code"]
        name = rule["name"] or rule["category"] or code
        if not rule["enabled"]:
            name += "（已停用）"
        elif not rule["category"]:
            name += "（未配置场景）"
        options.append(name + RULE_SEPARATOR + code)
    options = sorted(set(options))
    if options:
        lookup = book.create_sheet("规则选项")
        for label in options:
            lookup.append([label])
            lookup.cell(lookup.max_row, 1).data_type = "s"
        lookup.sheet_state = "hidden"
        book.defined_names.add(DefinedName("InspectionRules", attr_text=f"'{lookup.title}'!$A$1:$A${len(options)}"))
        rule_column = get_column_letter(next(i for i, (_, key) in enumerate(columns, 1) if key == "rule_code"))
        validation = DataValidation(type="list", formula1="InspectionRules", showDropDown=False,
                                    allow_blank=False, showErrorMessage=True, errorStyle="stop",
                                    errorTitle="请选择巡检规则", error="请从下拉列表选择有效的 AI 巡检规则。")
        sheet.add_data_validation(validation)
        validation.add(f"{rule_column}2:{rule_column}{max_rows + 1}")
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def worksheet_as_csv(raw, max_rows):
    try:
        with ZipFile(BytesIO(raw)) as archive:
            members = archive.infolist()
            if len(members) > 128 or sum(item.file_size for item in members) > 12 * 1024 * 1024:
                raise HTTPException(413, "Excel 文件解压后过大，请使用批导模板分批上传")
        book = load_workbook(BytesIO(raw), read_only=True, keep_links=False)
        try:
            if SHEET_NAME not in book.sheetnames:
                raise HTTPException(422, "Excel 中缺少「摄像头点位」工作表，请使用批导模板")
            sheet = book[SHEET_NAME]
            if (sheet.max_column or 0) > 32:
                raise HTTPException(422, "Excel 列数超出模板范围")
            if (sheet.max_row or 0) > max_rows + 1:
                raise HTTPException(422, f"请在模板的前 {max_rows} 行内填写点位")
            output = StringIO()
            writer = csv.writer(output)
            for row_number, row in enumerate(sheet.iter_rows(max_col=sheet.max_column or 12), 1):
                values = [cell.value for cell in row]
                if row_number > max_rows + 1:
                    raise HTTPException(422, f"请在模板的前 {max_rows} 行内填写点位")
                if any(cell.data_type in ("f", "e") for cell in row):
                    raise HTTPException(422, f"第 {row_number} 行包含公式或错误值，请粘贴为普通值")
                writer.writerow([value.strftime("%H:%M") if isinstance(value, time) and not (value.second or value.microsecond)
                                 else value for value in values])
            return output.getvalue()
        finally:
            book.close()
    except (BadZipFile, InvalidFileException, DefusedXmlException, ParseError, KeyError, TypeError, ValueError, OSError):
        raise HTTPException(422, "无法读取 Excel 文件，请使用批导模板重新保存后上传") from None
