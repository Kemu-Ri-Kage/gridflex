// Where the page reads the chain. Filled in after the mainnet tape-out
// (web/tapeout/deploy.ts --processor ... writes web/tapeout/deployed.json).
// For a local rehearsal, override in the URL:
//   ?rpc=http://127.0.0.1:8549&circuits=0x...&circuit=9
window.GRIDFLEX_TAPEOUT = {
  // TapeOut on X Layer mainnet (chain 196)
  mainnetRpc: 'https://xlayerrpc.okx.com',
  circuits: null, // the processor's circuits contract
  circuitId: null, // the circuit NFT id from the tape-out
  processorName: 'Genesis CPU X',
  // GRIDFLEX price oracle on X Layer testnet (chain 1952)
  oracleRpc: 'https://testrpc.xlayer.tech',
  oracle: '0x970cefFC0e75bCa245F3337715992ad520A4D561',
};
