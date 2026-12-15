//! Test-only program: re-sends its instruction data to another program through
//! CPI. The first account is the target program; every other account is passed
//! on in order with its signer and writable flags unchanged. Signatures of the
//! outer transaction carry into the CPI, so an owner who signed the outer
//! transaction also signs the inner one — which is exactly what Token-2022's
//! CPI guard blocks.

use solana_program::{
    account_info::AccountInfo,
    entrypoint,
    entrypoint::ProgramResult,
    instruction::{AccountMeta, Instruction},
    program::invoke,
    program_error::ProgramError,
    pubkey::Pubkey,
};

entrypoint!(process_instruction);

pub fn process_instruction(
    _program_id: &Pubkey,
    accounts: &[AccountInfo],
    instruction_data: &[u8],
) -> ProgramResult {
    let (target, rest) = accounts.split_first().ok_or(ProgramError::NotEnoughAccountKeys)?;
    let metas = rest
        .iter()
        .map(|a| AccountMeta {
            pubkey: *a.key,
            is_signer: a.is_signer,
            is_writable: a.is_writable,
        })
        .collect();
    let ix = Instruction {
        program_id: *target.key,
        accounts: metas,
        data: instruction_data.to_vec(),
    };
    invoke(&ix, accounts)
}
