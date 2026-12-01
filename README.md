**CSNETWK Machine Project: 7WD — A Peer-to-Peer UDP Protocol for the Board Game 7 Wonders**

**Overview:** A fully decentralized, peer-to-peer card-drafting game system following the 7 Wonders Draft Protocol (7WD) v1.

**Course:** CSNETWK - Introduction to Computer Networks
**Section:** S01

**Members:**
Derk Cheng
Craig Xander Hing
Sean Gabriel Lim
Elijah Rexson Mayor

**Programming Language:** Python

**Build and run instructions, including how to enable verbose mode**
> Prerequisites
 - Python must be installed on your device to execute the peer instances.
 - The files from the ZIP folder must be extracted or downloaded from the project repository link, and ensure they are all in the same directory.
 - UDP socket communication must be allowed across the configured ports/hosts for every peer instance.

> Executing peer instances
 - A terminal window must be opened for every peer instance to be initiated.
 - The peer entry must be executed with its corresponding network/peer parameters, specifically for port, host, and peer configuration/ID.

> Toggle & enable verbose mode
 - Begin every peer instance with the startup argument/verbose flag.
 - While a peer is being executed, the verbose mode must be toggled either on or off at runtime.
 - Every peer displays all sent and received messages for that instance to the console in an understandable labelled format when verbose mode is enabled.

**Work Distribution Matrix**
Derk Cheng
- Randomness Ceremony & Ring/Wonder/Guild derivation (commit-reveal)
 > ceremony.py

- Draft Turn engine (commit-reveal, hand pass, all Ages and turns)
 > draft.py
 > game_core.py

- Peer disconnection consensus & error handling
 > disconnect.py

Craig Xander Hing
- Resource Trading logic
 > resource_trading.py

- Message serialisation/deserialisation (all message types) 
 > codec.py

- Testing & interoperability 
 > test_7wd.py

Sean Gabriel Lim
- UDP socket handling, message framing, and per-peer channel management
 > filename.py
 > filename.py
 > filename.py

- Lobby Phase: presence gossip, roster convergence, session formation 
 > constants.py
 > MP.py
 > states.py

Elijah Rexson Mayor
- Military Resolution & End-of-Game scoring consensus
 > military_scoring.py
 > scoring_constants.py

- Verbose mode (message logging, toggle on/off)
 > name_messages.py
 > verboseLogger.py

- README / documentation / AI disclosure
  > README.md

**AI Usage:**
AI-assisted tools were used during the creation of this machine project to assist with the following tasks:
1. Military Resolution & End-of-Game scoring consensus
   > Debugging code snippets
     - AI-assisted tool: Gemini
     - Overview: AI was used to debug and recognize indentation and syntax in Python. It mainly focused on the 'calculated_sum' in "check_score_account", formatting the import, and            returning 'None' within numerous return statements. It also evaluated additional functions: the scoring category/treasuring, military resolution, end-game packet/payload                builders, and scientific wildcard combo.
   > Protocol and Assembling Constants
     - AI-assisted tool: Gemini
     - Overview: AI was used to arrange the scoring of the end-of-game and timeout figures. It was also organized for the constants of error/disconnect nodes and end-of-age.
     
2. Verbose mode (message logging, toggle on/off)
   > Runtime logic and Debugging code snippets
     - AI-assisted tool: Gemini
     - Overview: AI was used to debug and recognize indentation and syntax in Python. It mainly focused on the timestamp method calls, constructor "__init__", payload/bytearray              handling in "messageLog", and formatting print statements. It also toggled snippets of the code using booleans, and logging/unpacketing packets were made in "logRawPacket."
   > Mapping names of messages
     - AI-assisted tool: Gemini
     - Overview: AI was used to format codes for message types in "get_name_message." It also verified that the names/codes of message types align with the protocol/scoring constants.
       
3. Randomness Ceremony, Draft Turn engine, and Peer disconnection consensus & error handling
   > Testing and debugging
     - AI-assisted tool: Gemini
     - Overview: AI was used to find deadlocks and inconsistent disconnections in a literal reading of the RFC, which were then fixed.
   > Type of AI usage
     - AI-assisted tool: Tool
     - Overview: How it was used.
  
4. Message serialisation/deserialisation (all message types), Interoperability helper formatting, Unit testing and debugging
   > Bug fixes
     - AI-assisted tool: Gemini
     - Overview: AI was used to fix bugs caught during review, including preventing double-counting of seller coins across RESOURCE_BUY and ACTION_ANNOUNCE, adding PROTOCOL_VIOLATION checks for unaffordable reveals and invalid zero-cost chains, and auto-wrapping GameCore.tick().
   > Specification requirement help
     - AI-assisted tool: Tool
     - Overview: AI was used to ensure strict compliance with RFC Sections 5 and 8 (reserved bits, sentinel 0xFFFF, field types, and error codes) in the codec.py code.

5. Project task name
   > Type of AI usage
     - AI-assisted tool: Tool
     - Overview: How it was used.
   > Type of AI usage
     - AI-assisted tool: Tool
     - Overview: How it was used.

**Known limitations and deviations from the RFC**
> Military Resolution & End-of-Game scoring consensus
  - The 7WD functions without a central bank, referee, or dealer; each peer autonomously calculates and counterchecks scores from the game state's local perspective (with peer            disconnections managed by consensus instead of unilateral action).
  - Any divergence in edge cases or peer game state in the applied consensus/scoring logic can influence score agreement.
> Project task name
  - Description.
  - Description.
