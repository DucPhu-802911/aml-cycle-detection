import { describe, expect, it } from 'vitest'
import { formatReason, sanctionsMatch } from './format'

const evidence = {
  list: 'OFAC_SDN',
  entry_id: '1234',
  listed_name: 'EXAMPLE TRADING LLC',
  matched_name: 'EXAMPLE TRADE CO',
  is_alias: true,
  screened_name: 'Example Trade Company',
}

describe('sanctions alerts', () => {
  it('name the list, the listed entry, the alias that matched and the screened name', () => {
    expect(sanctionsMatch({ source: 'sanctions', evidence })).toEqual({
      listed: 'OFAC SDN list: EXAMPLE TRADING LLC (alias: EXAMPLE TRADE CO) · entry 1234',
      screened: 'Example Trade Company',
    })
  })
  it('do not repeat a match on the main name', () => {
    const e = { ...evidence, list: 'UN', matched_name: evidence.listed_name, is_alias: false }
    expect(sanctionsMatch({ source: 'sanctions', evidence: e })?.listed).toBe(
      'UN Security Council list: EXAMPLE TRADING LLC · entry 1234'
    )
  })
  it('say so when the evidence is incomplete, and other sources have no match', () => {
    expect(sanctionsMatch({ source: 'sanctions', evidence: {} })?.listed).toBe('Sanctions list: name not recorded')
    expect(sanctionsMatch({ source: 'typology', evidence })).toBeNull()
  })
  it('explain the matcher codes in words and leave other reasons alone', () => {
    expect(['fuzzy_match', 'token_order_invariant', 'jaro_winkler=0.941'].map(formatReason)).toEqual([
      'Similar name',
      'Same words in another order',
      'Spelling similarity: 0.941',
    ])
    expect(formatReason('Account sent to 7 recipients (threshold = 5)')).toBe('Account sent to 7 recipients (threshold = 5)')
  })
})
