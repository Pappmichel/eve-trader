type FormulaCounts = {
  formulas_owned?: number | null
  formulas_needed?: number | null
  formulas_needed_next_window?: number | null
  formulas_to_buy?: number | null
}

/** " · formulas owned/needed now", plus the next window's need when it is
 * higher and the Buy List's purchase: formulas for the next window are
 * bought now (D11), so "owned/needed" alone does not explain the Buy List. */
export function formulasText(row: FormulaCounts): string {
  if (row.formulas_owned == null || row.formulas_needed == null) return ''
  let text = ` · formulas ${row.formulas_owned}/${row.formulas_needed}`
  const next = row.formulas_needed_next_window ?? 0
  if (next > row.formulas_needed) text += ` · next window ${next}`
  if ((row.formulas_to_buy ?? 0) > 0) text += ` · buy ${row.formulas_to_buy}`
  return text
}
